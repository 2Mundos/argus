---
status: partial
created: 2026-10-24
updated: 2026-12-25
---

# Failure classes

# 1. Purpose and Scope

Before this spec every failed attempt was retried by one rule
(`failures + 1 < max_attempts`), whatever went wrong. A failure that will repeat
identically (no repository, an executor that cannot log in) burns the whole
attempt budget, and a model that
said the task cannot be done is asked again twice. Production data (2026-10-16
to 2026-10-24, [worker efficiency](../drafts/2026-10-24.worker-efficiency.draft.md)
P6 and the preflight half of P2): about 20 failures reported "no checkout in
/workspace" and were retried into the same empty workspace, and an outer `catch`
in the NanoClaw channel (since retired, [native worker](native-worker.spec.md))
reported every error after the account step as "repository credential
unavailable".

This spec:

1. gives every failure reason one class, in one table;
2. lets the class pick the retry action;
3. adds a deterministic worker preflight that blocks with a typed reason before
   any model work, and gives each later step its own reason.

What is not built is listed under **Open items**.

# 2. Non-Goals

- Argus owns the task workspace ([task workspace](task-workspace.spec.md)). No
  session resume by the native worker (P4): the automatic resume of 3.2 requeues
  the task into a new attempt, and the native worker never sends a
  `native_session`, so it starts a new session and does not resume the old
  conversation. The server does offer a session: a `session_lost` fail that
  carries a `native_session` is kept by `quota_resume.record_session` and offered
  to the next same-node claim ([session continuity](session-continuity.spec.md)
  3.4; `accounts/service/failover.py`). Only a sender of that field gets it.
- No change to admission (`quota`, `account_unavailable`;
  [account selection](account-selection.spec.md)) or to difficulty escalation
  ([task difficulty](task-difficulty.spec.md)).
- The server reads free-form error text only where 3.2 and 3.5 name it: the
  expired-login patterns (`AUTH_EXPIRED_OUTPUT` in `quota.py`, which also reads the
  native worker's `auth_rejected:` head), and the provider notices of a
  `provider_failure`. Each changes the class or action only as 3.2 states. One
  fixed text is also read: the worker's `channel_error` fail that quotes Argus's
  `(422 deliverable_missing)` refusal marks a task as eligible for the delivery
  reconciliation ([deliverable](task-deliverable.spec.md) 3.8). It changes no
  class and no action.
- A `channel_error` fail may carry `details` (the bounded 422 `validation_failed`
  reasons of a refused reply, at most 20 of 300 characters): they are appended to
  `error`, kept in the `task.fail` event data and written to the task log, with no
  effect on the class ([pre-merge review](pre-merge-independent-review.spec.md) 3.7).
- No new service. The schema adds two nullable columns (`tasks.retry_at`,
  `tasks.session_gone_at`), one flag (`tasks.oom_kill`) and one counter
  (`pools.oom_streak`); see 3.2 and 3.2.1.

# 3. Decisions Made

## 3.1 One table of classes

`argus_core.tasks.FAILURE_CLASS` maps each reason to a class. Fleet, the fail
service and the dashboard read it; nothing else maps reasons.

| Class | Reasons |
| --- | --- |
| `admission` | `quota`, `account_unavailable` |
| `environment` | `env_*` block reasons (3.3), `worker_env` (3.4), `env_oom` (3.2; the promoted, pool-level block only, not a per-task reason), `env_provider_auth` (3.2), `env_disk_full` ([operations](operations.spec.md) 3.5), `runtime_switch_failed` |
| `transient` | `provider_failure`, `channel_error`, `execution_lease_missing` |
| `session` | `session_lost`, `stalled`, `timeout`, `lease_expired`, `agent_ended`; fact `oom_kill` (the session container was OOM-killed) |
| `task` | `worker_fail`, `context_overflow`, `verification_failed` |

A reason not in the table is `task`. Fleet's `classify_failure` keeps its
reasons; the failures report adds `retry_class` to each group and a count per
class (`by_class`).

## 3.2 The class picks the action

| Class | Action | Spends an attempt |
| --- | --- | --- |
| `admission` | requeue, `awaiting_quota`, or pause in place (`pause_reason = 'quota'`) on a `steer`-capable claim | no |
| `environment` | `blocked` with the reason (`env_*`, including `env_provider_auth`, below, `worker_env` or `runtime_switch_failed`); inbox row; a manager unblocks | no |
| `transient` | requeue after a backoff (below) | yes |
| `session` | requeue once after a confirmed exit; a further automatic requeue needs progress since the last automatic resume, else the task fails with the cause | yes |
| `task` | escalating reasons: requeue one difficulty up, as today; `worker_fail`: `blocked` as `worker_gave_up` | yes |

- **Provider credential failures are environmental.** A `provider_failure` whose
  error starts (after the runner's own prefix) with HTTP 401 or 403, `token_expired`,
  `credential_rejected`, `auth_rejected`, `auth_missing`, `codex_credential_missing` (the Codex harness found no
  sentinel credential, [Codex accounts](codex-accounts.spec.md) 3), `invalid_api_key` or
  "not logged in" is class `environment`, whatever the account: re-running the
  attempt cannot fix a credential the provider refused (`failure_class`
  `provider_auth`, or `auth_expired` for an expired login). Account failover
  ([account selection](account-selection.spec.md)) still runs first when the agent
  holds a matching account lease; when it does not apply, `POST /tasks/{id}/fail`
  blocks the task as `env_provider_auth` with the sanitized provider text as
  `error` and in `progress_message`, in the `task.block` event, and spends no
  attempt (`failures` unchanged). Argus writes this reason itself: a worker cannot
  send it as a block. The block is not a failure of the agent: the agent stays
  `active`, nothing expires, and no instance is recycled. An unblock retries it
  once an operator has fixed the account, so a dead provider is never retried in
  a loop. The same words under `worker_fail` or `channel_error` stay
  `implementation`: the work's own text is not evidence (3.5). Genuine
  implementation failures count exactly as before.
- **A login the engine reports as refused.** Each engine words it differently (Claude's
  `authentication_failed` and `Invalid API key`, Codex's `unexpected status 401
  Unauthorized`, Muse's rejected `META_API_KEY`), and most of those words match no
  pattern. The native worker therefore sends `auth_rejected: <the engine's words>` as
  the `provider_failure`, and nothing else before it: a separate
  `account.auth_rejected` report would release the lease the failure is judged by.
  With the engine lease held this is an expired login (next bullet); without one it
  blocks as `env_provider_auth`. On an execution route the worker reports `advance`
  with reason `auth_expired`. A Codex 401 counts only in the CLI's own turn error or
  stderr, never in the output of a command the model ran.
- **An expired login is the account's failure, not the task's.** Engine output
  (the `provider_failure` error, or the stderr tail of a `session_lost`) that
  matches one row of the `AUTH_EXPIRED_OUTPUT` table in `quota.py` (HTTP 401 with
  `token_expired`, "Provided authentication token is expired", "Please try signing
  in again", Codex "workspace routing discovery unauthorized (401)" and
  `unauthorized_unknown`, "OAuth token has expired", `authentication_error`, and the
  native worker's `auth_rejected:` head), or a `provider_failure` that starts with an
  expired-login notice of the leased provider (`HTTP 401 Unauthorized`), while the agent
  holds an engine lease is class `auth_expired`. This is the one place that
  searches the output instead of its first words (3.5): the patterns are specific
  to a provider's own wording. `POST /tasks/{id}/fail` then records
  `account.auth_rejected` (the durable exclusion: the derived `lease_block`
  `auth_rejected`, see [account usage](account-usage.spec.md)) and
  `account.auth_expired` (account id, task id, attempt, matched pattern; never a
  token), opens one notice per account ([account
  selection](account-selection.spec.md) 3.14), releases the lease and ends the
  attempt (requeue, or `awaiting_quota` when no other account of its providers is
  left) with `failures` and `attempt` unchanged. `auth_expired` never pauses in
  place ([session continuity](session-continuity.spec.md) 3.3). The blocked
  account is no candidate at the next claim, so another account of the same
  provider, or the next chain alternative, serves it. A task on an explicit
  execution route reaches the same result through `POST /tasks/{id}/execution`
  with `action` `advance` and reason `auth_expired`
  ([execution chains](execution-chains.spec.md)): the failed alternative's
  account is blocked with the same events and notice, the attempt is requeued
  with `failures` and `attempt` unchanged, and the cursor moves to the next
  alternative. With no alternative left the task blocks as
  `execution_chain_exhausted` (not failed) until an account is marked available.
- **An agy 401 is not an expired login.** NanoClaw's `agy` provider (Google
  accounts) reports a 401 as `providerFailure {provider: "agy", kind: "auth_expired"}`.
  The vault copy of the Google token may only be stale, so it is no evidence against
  the account. The native worker (`_recover_agy_auth` in `sessions/engine.py`) forces
  one credential refresh and sends the turn again
  ([Google accounts](google-accounts.spec.md), "Mid-lease credential refresh"). When
  that does not yield a usable credential, the attempt ends with the fixed text
  "Antigravity (agy) rejected the Google credential and the refreshed one" as
  `provider_failure`. That reason is class `transient` (3.1), not `task`: the text
  matches no pattern above, so the attempt is requeued after backoff and spends an
  attempt. On an execution route it is an `advance` with reason `provider_protocol`:
  no `account.auth_rejected`, no `auth_expired` block, no notice. Only
  `409 credential_refresh_rejected` from the refresh endpoint is the account's
  permanent failure: the worker then fails with the refresh's own text, and on an
  execution route with reason `auth_expired`, and the server records that rejection
  itself (`accounts/routes.py`).
- **Backoff.** A `transient` fail that requeues sets `tasks.retry_at` to
  `tx.now + min(60 · 2^(failures − 1), 900)` s, `failures` counted after this
  fail (60 s, 120 s, 240 s, …, at most 15 min). `claim()` skips a ready task
  whose `retry_at` is after `tx.now`; any other transition clears `retry_at`.
  Migration `0047_task_retry_at.sql`.
- **Gave up.** A `worker_fail` that leaves attempts in the budget blocks the task
  as `worker_gave_up` instead of requeueing it, with the worker's text as `error`.
  The inbox shows it like any block; unblock retries it, cancel ends it, keeping the block reason and naming the actor in `progress_message` and the `task.cancel` event. A
  `worker_fail` on the last attempt fails the task, as today.
- **Session resume.** `session_lost` and `agent_ended` are the unexpected exits
  and follow the rule below. `stalled`, `timeout` and `lease_expired` are not
  exits the host confirmed, and keep today's rule: requeue at once.
- **Automatic resume rule** (for `session_lost` and `agent_ended`):
  - A **confirmed exit** means the old container is confirmed gone. No new check
    is added; the existing evidence is reused:
    - `session_lost`: the worker sends it only after it has removed the session's
      container and Docker has shown it gone for 90 s without a break. That check
      is the confirmation. It covers a container that exits on its own (also under
      a paused claim, or when the running turn is what notices), an engine session
      that ends without a result and a failed `docker exec`; the worker stops the
      container of the last two. The claim is renewed meanwhile, and no steer starts
      a turn. If the claim ends first, nothing is sent. If Docker does not confirm
      it within 10 min, the attempt ends as `channel_error`, which is no confirmed
      exit.
    - `agent_ended` (the reaper ends a lost or departed agent): confirmed only
      when the host's lease observations for this attempt, after its claim, saw
      the session `gone` without a break for the same 90 s grace, up to the last
      one (stall visibility 3.7). Each heartbeat's `gone` starts or extends
      `tasks.session_gone_at` (migration `0059_task_session_gone_at.sql`); the
      native worker sends the session state of its exact container with every
      heartbeat once there is one; any
      other session state, or a renewal without an observation, clears it, and a
      claim or an expiry resets it. One `gone` listing (a container restart, a
      gap) is not a confirmation. Without it, the exit is not confirmed and keeps
      today's rule (requeue at once).
    - `stalled`, `timeout` and `lease_expired` are never confirmed exits.
  - The first confirmed exit of a task requeues it, as long as `max_attempts`
    allows. It records `task.auto_resumed` (new event; actor: the failing agent,
    or `system` for the reaper; data `{attempt, reason}`, no error text) in the
    fail transaction.
  - A later confirmed exit requeues only if **progress** was recorded for the
    claimed attempt after the latest `task.auto_resumed`. Progress is a
    `task.progress` event of this task whose `data.attempt` is the claimed
    attempt (attempt numbers only grow within an epoch, and a late write of an
    earlier attempt is refused). A milestone (`data.kind` set) is a
    `task.progress` event and counts. Nothing else counts: heartbeats
    and their `activity_at`, live log lines, failure notices, the
    `progress_message` column (the server writes it too), and progress of
    another task or an earlier attempt.
  - Otherwise the task fails with the cause: the attempt is spent, the task is
    `failed` whatever is left of `max_attempts`, and its `error` is the exit's own
    text (for `session_lost` the container's exit code, whether it exited or the
    worker stopped it, and the redacted stderr excerpt the
    worker sends, at most 2 KiB, with the `stderr-tail` artifact as the full
    tail; the server keeps at most 2,048 UTF-8 bytes, cut on a character
    boundary). The reaper's own `error` is built from ids, times and enum names,
    never session output. The `task.fail` (or
    `task.expire`) event carries `auto_resume: "no_progress"`. A retry is the
    operator's act.
  - `POST /tasks/{id}/retry` and an operator's unblock (any actor but `system`:
    the unblock route, an answered decision, a manager's runtime release) start a
    new **recovery epoch**: events before the latest such `task.retried` or
    `task.unblock` are ignored. Unblocks the server does on its own (a quota
    wake, a finished runtime build) do not, so a crash loop that passes through
    a quota wait stays bounded.
  - The rule is checkable from the events: `task.auto_resumed`, `task.progress`,
    `task.retried` and `task.unblock` for one task, no counter column. Each lookup is one seek on the partial index
    `events_task_kind (subject_id, kind, id) WHERE subject_type = 'task'`
    (migration `0058_events_task_kind.sql`), newest first or `LIMIT 1`; no scan of
    the event log.
  - The fail is fenced as every worker write (agent, attempt, state): a repeated
    or late fail of the same attempt is a `409` and records nothing, so one exit
    records at most one `task.auto_resumed`.
  - **What posts progress.** A native turn that ends successfully is a completion or
    a question (3.4), so the worker posts no plain reply as progress. `task.progress`
    comes from the session's `argus-task` signals and milestones and from the pull
    request links the worker relays.
- `max_attempts` keeps its meaning: the cap on counted failures. `attempt`
  counts claims and is bumped on every claim; `failures` counts the failures
  that count (a worker fail or an expiry) and is what `max_attempts` limits, so
  `attempt` may exceed `max_attempts`. These paths claim again without spending
  `failures`: a provider quota pause, an admission failure, a runtime still
  preparing, an operator requeue or release, and a review rejection. A retry of
  a failed task resets `failures` to 0 and `attempt` to 0, so the next claim is
  attempt 1. The two values are never compared with each other.
- **Environment retry budget.** An `environment` block that an operator unblocks and
  that repeats is capped: `RETRY_BUDGET` (`argus_core.tasks`) allows 5 environment
  blocks since the task was created or last operator-`retry`ed. The block that would be
  the 6th ends the task `failed` (terminal, no automatic way back to `ready`) with the
  reason, `retry budget of 5 blocks spent` and the last error, and its event data keeps
  `retry_class`. Operator `retry` resets the budget, as it resets attempt and failures.
  The budget counts blocks of this class only (3.1); a quota pause (`awaiting_quota` or
  pause-in-place) is admission
  and never counts, and a block itself spends no failure (the `env_oom` promotion spends
  the OOM-killed attempt). Only the worker's block (`POST /tasks/{id}/block`) checks the
  budget: the blocks Argus writes on a fail (`env_provider_auth`, `env_oom`) are counted
  but never end the task (Open items).
- **Login expiry and quota name the account.** The actionable inbox (`get_inbox
  view=actionable`) gives a task blocked as `env_provider_auth`, `awaiting_quota` or
  `no_account` one `next` hint `fix_account`, naming the leased account (or
  `no account leased`) and the operator action (log in again, wait for the reset, add an
  account), and says no attempt was spent; then `unblock_task`.
- **OOM.** `env_oom` blocks after 2 consecutive OOM-killed sessions on one pool.
  Before that, an OOM-killed session is a `session` attempt as today, with the
  `oom_kill` fact recorded on the failure row. 3.2.1 defines it.

### 3.2.1 OOM evidence and the `env_oom` promotion

- **Evidence.** Only the container runtime's own exit state of the exact session
  container of this claim counts. When that container exits on its own, the worker
  reads `docker inspect` of it (by its name) as structured data: `State.Running`,
  `State.ExitCode`, `State.OOMKilled` and `Name`. The session was OOM-killed only
  when the container is not running, `OOMKilled` is the boolean `true`, the exit
  code is exactly `137`, and the inspected `Name` is the attempt's container.
  Anything else is no evidence: exit 137 alone (a `SIGKILL`, a `docker kill`,
  a `docker stop` past its grace), a stop the worker made (3.2), any other exit code,
  `OOMKilled` false or missing, a running container, an inspect that fails, times
  out or answers unparsable output, and another container's state. Log and stderr
  text, model output and error prose never set it, whatever they say ("Out of
  memory", "OOMKilled"). Only container-cgroup kills are seen: a pool without a
  memory limit, or a host-wide OOM kill, produces no evidence.
- **The fact.** The worker adds `oom_kill: true` to `POST /tasks/{id}/fail` only
  with that evidence; otherwise the field is absent. The server accepts it only
  with `reason: session_lost` (`422` otherwise) and from the lease holder, fenced
  as every fail (agent, attempt, state): a stale, repeated or foreign fail is a
  `409` and records nothing, the streak included. The reaper never sets it. The
  fact is stored on the task as `tasks.oom_kill` (`1` when the attempt that ended
  last was OOM-killed, `0` after any other end of a claim and after a retry) and
  in the `task.fail` or `task.block` event data as `oom_kill: true` with `pool`
  and `oom_streak`.
- **Pool.** The pool is the server's: the failing agent's `agents.instance_id` →
  `instances.pool`. The request names no pool, and a field it adds is ignored. An
  agent outside any pool records the fact but has no streak and never promotes.
- **Streak.** `pools.oom_streak` counts the pool's consecutive OOM-killed session
  exits. Per pool, never across pools; every task on the pool shares it. An
  evidence-bearing `session_lost` fail adds one. Any other end of an attempt by an
  agent of the pool sets it to 0: a `complete`, any other `fail` (a
  `session_lost` without the fact included) and a reaper expiry (`stalled`,
  `timeout`, `lease_expired`, `agent_ended`). Admission fails (`quota`,
  `account_unavailable`), blocks and releases never ran to an outcome and leave
  it. An operator's unblock of an `env_oom` block (any actor but `system`) and a
  change of the pool's `memory_mb` set it to 0; a retry does not.
- **Promotion.** The streak is read and written in the fail's own
  `Database.write()` transaction, after the fence, so concurrent fails on one
  pool are serialized by the single writer: none is counted twice or skipped,
  and at most one decides each step. With the streak after this fail:
  - below 2, the attempt is a `session` exit under 3.2 (spent, the automatic
    resume rule and its progress gate apply unchanged);
  - at 2 or more, when attempts are left (`failures + 1 < max_attempts`), the
    task is `blocked` as `env_oom` (class `environment`) instead: the attempt is
    spent (`failures + 1`), no further one is, and no `task.auto_resumed` is
    recorded. The block happens before the progress gate is read: a human
    decides next. The claim is released as for any block; `error` keeps the
    exit's own text (container, exit code, the redacted excerpt), the
    `stderr-tail` artifact and the checkpoint/WIP are untouched. The `task.block`
    event carries `reason: env_oom`, `cause: session_lost`, `oom_kill`, `pool`,
    `oom_streak` and `error`;
  - on the last attempt the task fails as today: the cap wins over a block, and
    the fact is still recorded and the streak counted.
  The streak stays at 2 or more after a promotion, so the pool's next OOM-killed
  session blocks too, until an operator unblocks or the pool's memory changes.
- **Unblock and retry.** Unblocking an `env_oom` task requeues it with its
  `failures` kept and starts a new recovery epoch (3.2), and resets the pool's
  streak; the next OOM-killed session of the pool is a `session` exit again
  (one automatic resume at most without progress), the one after it blocks
  again. `max_attempts` bounds the whole loop, so it cannot crash-loop; nothing
  bypasses the cap or the progress gate.
- **Visibility.** The task read model carries `oom_kill`, `block_reason: env_oom`
  and the preserved `error`; the inbox shows the block. Fleet health lists each
  pool's `oom_streak` and groups the promoted blocks as `env_oom` (class
  `environment`) next to the `session_lost` fails ([fleet health](fleet-health.spec.md)).

## 3.3 Worker preflight

Before the session container starts, the native worker runs the repository
preflight (3.3.1), then prepares the task workspace, the required task inputs and
the selected integrations. The first refusal calls `POST /tasks/{id}/block` with
its reason and a short `error`, then ends the attempt. No model session starts and
no attempt is spent.

| Check | Reason |
| --- | --- |
| The task's project has no repository URL in the pool map but the task needs write or a configured project checkout | `env_repository_unconfigured` |
| The project's forge credential is leased for the attempt, and the lease is for this repository (3.3.1) | `env_repository_unavailable` |
| The repository answers a read through the credential proxy (3.3.1) | `env_repository_unreachable` |
| For a task with `repository:write`, the forge does not refuse a push (3.3.1) | `env_repository_unavailable` |
| The task workspace has a place: the agent group dir is known and the task has a repository URL | `env_workspace_unconfigured` |
| The task workspace can be created and read (no `EACCES`, `EPERM` or `EROFS`) | `env_workspace_permission` |
| The task workspace is a real directory under the workspaces root and a git repository | `env_workspace_invalid` |
| Its `origin` is the task's repository URL, without credentials (a GitHub owner and repository may differ in letter case only) | `env_workspace_remote_mismatch` |
| A checkpoint is expected but missing, incomplete, or from another node (no proven transport) | `env_checkpoint_unavailable` |
| A checkpoint's hashes, identity, paths or permissions fail validation | `env_checkpoint_invalid` |
| The workspace already holds work that differs from the checkpoint | `env_checkpoint_conflict` |
| Another holder has the task's checkpoint lease | `env_checkpoint_busy` |
| The work exceeds the checkpoint size limit | `env_checkpoint_limit` |
| Its HEAD is the task branch | `env_workspace_branch_mismatch` |
| Its HEAD is the task branch, or no commit of the task branch or a detached HEAD is missing from every remote-tracking ref | `env_workspace_unpreserved_commits` |
| A new workspace stays within `ARGUS_TASK_WORKSPACE_MAX` | `env_workspace_limit` |
| A retry that starts an empty workspace has every earlier attempt on another instance proven to hold nothing, or restorable ([task workspace](task-workspace.spec.md) 3.7) | `env_workspace_prior_unverified`, `env_workspace_prior_unavailable` |
| A required task input is listed, shared and downloadable ([task inputs](task-inputs.spec.md) 3.6) | `env_input_unavailable` |
| A required task input has a safe name and destination, and its size and SHA-256 match after the retry | `env_input_invalid` |
| The task inputs stay within the per-input, per-task and file-count limits | `env_input_limit` |
| Every selected integration is active, unexpired, validated, its credential is in the store, and an MCP one has a usable tool policy ([integrations](integrations.spec.md) 3.6) | `env_integration_unavailable` |
| The worker's engine and any delegated executor are Claude | `env_integration_unsupported` |
| The attempt's kubeconfig directory is private, not a link, and the credential matches the selection | `env_integration_invalid` |
| The worker's Kubernetes route listens where sessions reach it, and opens a tunnel to each selected cluster's exact `host:port` at a non-internal address (integrations 3.6 Route); its MCP broker listens there and reaches each selected MCP server, which accepts the token (3.6 MCP broker) | `env_integration_route_unavailable` |
| Through that tunnel, each cluster's TLS handshake verifies against the integration's CA and names its host: nothing in between terminates TLS (integrations 3.6 Route); each MCP server's certificate verifies against the public roots | `env_integration_gateway_intercepts` |
| A guarded engine's managed settings register the command guard hook, when the guard is enabled ([command guard](command-guard.spec.md) 3) | `env_guard_missing` (not run by the native worker; Open items) |

- The workspace checks run for every task whose project has a configured
  repository, after the repository checks; [task workspace](task-workspace.spec.md)
  3.4 defines them.
- The input checks run for every task with a required input, before the
  workspace is prepared and before any model runs
  ([task inputs](task-inputs.spec.md) 3.4).
- The integration checks run for every task that selected an integration, after
  the inputs and before any model runs ([integrations](integrations.spec.md) 3.6).

### 3.3.1 Repository preflight

The worker runs the preflight in its own process, before it touches the workspace. No
container or model starts for its steps:

1. **Lease.** The attempt's repository lease, whose credential the
   [credential proxy](credential-proxy.spec.md) injects, must be for this repository's
   provider, host, owner and name, compared without case. Otherwise the outcome is
   `assignment_missing`.
2. **Read probe.** `git ls-remote --heads` on the repository's clone URL, through that proxy.
3. **Write probe**, only for a task with `repository:write`. `git push --dry-run` of an empty
   commit from a temporary repository, through the same proxy. The forge checks push
   permission before it answers, and a dry run sends no object and creates no ref.

| Outcome | When | Block reason |
| --- | --- | --- |
| `assignment_missing` | The lease is for another repository | `env_repository_unavailable` |
| `forge_denied` | Git reports a 401, a 403 or a denied credential | `env_repository_unreachable` |
| `network_failure` | Any other git failure, a timeout included | `env_repository_unreachable` |
| `session_failure` | The probe itself failed | `env_repository_unreachable` |
| `write_denied` | The read passed and the forge refuses the push with a 401, a 403 or a denied credential | `env_repository_unavailable` |

- The block `error` is `repository preflight <outcome>: <detail>`. The detail is printable,
  cut to 500 characters, and holds no URL userinfo, proxy value or token.
- There is no retry: the task is blocked, not failed, and no attempt is spent.
- A write probe that fails in any other way (a timeout, for example) is logged and the task
  starts: only a refusal proves that the push cannot work.
- For a read-only task a pass does not prove a credential on a public repository. For a write
  task it proves push permission on the repository, not on one branch: branch protection
  still answers at the push.

- `env_workspace_missing` is reserved for an agent group directory that stays
  missing for 90 s while the task is claimed ([stall visibility](stall-visibility.spec.md)
  3.7). The native worker sends no workspace observation, so nothing blocks with it
  (Open items).
- `env_executor_auth` stays reserved: no check sends it. An executor whose provider
  refuses its credential fails during the delegated run.
- `BlockRequest` gains an optional `error` (at most 1,500 characters, redacted by
  the sender), stored as the task's `error`. A worker may block
  only with a reason from `ENV_BLOCK_REASONS`, or with `answer_pending` to give back a claim
  whose question nobody answered ([worker questions](worker-questions.spec.md) 3.6); anything
  else is `422`.
- **Account lease.** A refused lease (`409`) fails the attempt as
  `account_unavailable` (class `admission`): no attempt is spent, and the task waits for
  an account or goes to another agent. A lease that was not delivered through the
  credential proxy, an unavailable proxy, a server error, and any lease error on an
  execution route (whose leases come with the claim) are `channel_error`, which backs
  off and is bounded by `max_attempts`.
- After the preflight, a report that Argus refuses permanently is `channel_error`
  with the server's words, and so is a session container that cannot be confirmed
  gone (3.2). A container that fails to start is reported as `worker_fail`, and an
  unexpected exception during preparation is not reported with a step reason (Open
  items).
- A blocked `env_*` task shows in the inbox under its project, as blocked tasks
  already do ([MCP operations](mcp-operations.spec.md) 3.2).

**Executor probe.** `argus-delegate EXECUTOR --auth-probe` is a command that no claim
runs: the native worker probes no executor before the session. It runs the delegate's own
pre-run gates (credential present for that executor, CLI installed: `--version`), then asks
the provider once whether it accepts the credential: one authenticated `GET .../models`
(a metadata list, no prompt, no model run), sent through the gateway proxy the environment
names (`HTTPS_PROXY`, CONNECT, the gateway's CA; a `NO_PROXY` host goes direct), 10 s
limit, no redirect followed, body discarded unread. An HTTPS request travels in TLS inside
the CONNECT tunnel; it never dials the provider itself, where only the placeholder would
reach it. The proxy URL's userinfo goes to the proxy as Basic `Proxy-Authorization` on the
CONNECT (and on a proxied plain-HTTP GET): the gateway injects only into an authenticated
CONNECT and splices an anonymous one, whose provider then sees the placeholder and answers
401. The credential goes only into that request's header; it is never printed, logged or
reported, and no `auth.json` is read. It exits 0 (proceed), 78 (no credentials), 79 (the
provider answered 401 or 403), 127 (not installed) or 124 (timeout).

Per executor (audit; the delegate's `providerRequest` is the code):

| Executor | Probe | Provider request | Without a request |
| --- | --- | --- | --- |
| `claude` | probed; the Claude stub restores the gateway sentinel | `GET api.anthropic.com/v1/models` with the env credential (API key, or the sentinel as a bearer token) | a `.credentials.json` login is not read: unproven; a redirected `ANTHROPIC_BASE_URL` (local harness) is unproven and gets no key |
| `codex` | probed; the Codex stub | `GET api.openai.com/v1/models` with `OPENAI_API_KEY` when it is in the env | a ChatGPT login lives only in `auth.json` (never read) and is served from another host: unproven |
| `agent` (Cursor) | probed; the Cursor stub | none | unproven: the gateway injects only on `/agent.v1.*` and `/aiserver.v1.*`, so there is no read-only call that is safe to make |
| `copilot` | probed; the gateway contribution sets the sentinel for the agent group | `GET api.individual.githubcopilot.com/models`, a path the vault injects on, with the sentinel | none |
| `agy` (Antigravity) | probed; the gateway contribution sets the `GEMINI_API_KEY` sentinel (API key mode) or mounts the `antigravity-oauth-token` stub (OAuth mode) | API key mode: `GET generativelanguage.googleapis.com/v1beta/models` (`x-goog-api-key`); OAuth mode: `GET www.googleapis.com/oauth2/v2/userinfo` (`Authorization: Bearer`) | none |
| `opencode` | probed for an explicitly leased custom/OpenRouter executor; scoped sentinel and settings from the gateway contribution | `GET openrouter.ai/api/v1/models` | native `auth.json`, attached-server and local routes are not probed |
| other custom account routes (on `codex`, `dsh`) | not probed | with settings and credential in the delegate env: `GET <base_url>/models` | no managed executor gateway contribution |
| local account (on `opencode`) | not probed | as above; the server ignores the token, so it sends the run's placeholder | same reason as custom |

Native and local OpenCode routes make no request, because a probe there would report as
missing a credential that is available only to the worker. See
[custom accounts](custom-accounts.spec.md) for the authorization boundary.

**Evidence matrix.** Each route has one of three statuses, kept in code as
`PROBE_EVIDENCE` (`packages/worker-tools/engines/argus-delegate.mjs`) and printed,
without reading any credential or making any request, by `argus-delegate --probe-matrix`:
`proven` (a 401, 403 or 2xx was observed from the real gateway), `mocked-only` (the
request and its classification are tested against mocks and local sockets only) and
`unprobed` (no request is made, so passing says nothing about the credential).
**No route is `proven`**: no probe session has been measured against the real
gateway. One worker-side transport receipt exists (below); it is from a worker's own
gateway lease, not from a probe session, so it does not change a status.

| Route | Status |
| --- | --- |
| `claude` (env credential), `codex` (`OPENAI_API_KEY`), `copilot`, `agy`, `opencode` (custom/OpenRouter), custom account | mocked-only |
| `claude` login file, `codex` ChatGPT login, `agent` (Cursor), native/attached `opencode`, local account | unprobed |

A probe report carries `evidence`: `mocked-only` when the provider answered 2xx, 401 or 403
(the classification is the same as before), and `unprobed` for every `unproven` answer
(other status, network error, no safe endpoint), so it is never read as a pass.
The fail-open default is unchanged.

**Transport acceptance.** `argus-delegate EXECUTOR --transport-check [--result-file F]` is
the operator-run check that the probe's request really travels through the gateway. It
runs the same pre-run gates and sends the executor's one `providerRequest` (same host,
path and header), then writes one receipt: `target` (host and path), `route`
(`connect` or `direct`), `connect_authenticated`, `connect_status`, `tls_gateway_ca`,
`ca_source`, `http_status`, `outcome`, `reason` and `duration_ms`. The receipt holds no
header, credential, sentinel, proxy userinfo or body; a denial body is read only to look
for the gateway's own error code (at most 4 KiB, never copied). Nothing is sent before
the tunnel and its TLS are checked:

| Outcome | Exit | Meaning |
| --- | --- | --- |
| `provider_accepted` | 0 | Authenticated CONNECT answered 200, the TLS certificate chains to the gateway-only CA, and the provider answered 2xx. |
| `provider_rejected` | 79 | Same tunnel and TLS, and the provider answered 401 or 403 with no gateway error code: a genuine rejection of the injected credential. |
| `connect_unauthenticated` | 69 | The proxy URL has no userinfo, so the CONNECT would be anonymous and the gateway would not inject. Nothing is sent. |
| `not_tunneled` | 69 | No proxy, or the host is in `NO_PROXY`: the request would go direct with the placeholder. Nothing is sent. |
| `connect_refused` | 69 | The proxy answered the CONNECT with a status other than 200 (`reason` names it). |
| `tls_not_gateway` | 69 | The handshake, verified against the gateway CA alone, failed on the chain or the host name (`reason` is the verification code), so the TLS did not end at the gateway. The request is not sent. |
| `gateway_denied` | 69 | A 401 or 403 that carries the gateway's own `access_restricted` or `app_not_connected` code: the agent has no grant for that host, not a provider rejection. |
| `inconclusive` | 75 | No safe request, no gateway-only CA (`NODE_EXTRA_CA_CERTS`, or an `SSL_CERT_FILE` holding exactly one certificate), a status other than 2xx, 401 or 403, a timeout or a network error. |
| `inconclusive` (`probe_gate`) | the gate's code | A pre-run gate failed (78 no credential, 127 no CLI); the receipt carries the gate's report and nothing is sent. |

Measured receipt (2026-11-28, worker `eos`, its own gateway lease, not a probe
session): `claude --transport-check` gave `route: "connect"`, `connect_authenticated:
true`, `connect_status: 200`, `tls_gateway_ca: true`, `http_status: 200`,
`outcome: "provider_accepted"`, exit 0. The same worker's `codex --transport-check` gave
`inconclusive` (`probe_gate`, no credential), exit 78. Every other outcome is shown
only against local sockets (mocks).

The probe keeps four states apart, and only the first three are failures:

1. **Credential present** in the session (exit 78 when absent). Presence only.
2. **CLI available** (`--version` answers; exit 127 when the binary is missing).
3. **Provider rejection**: the metadata request answered 401 or 403 (exit 79,
   `blocked: "auth_rejected"`, `provider: "rejected"`). Only these two statuses reject.
4. **Unknown / inconclusive**: any other status (404, 429, 5xx), a network or TLS error, a
   timeout, an executor with no safe request, a session that cannot finish, a failed
   teardown, a probe that throws, an image whose delegate lacks `--auth-probe` (exit 64),
   an unknown exit code, or a CLI whose `--version` does not answer in 15 s (exit 124,
   `inconclusive: "version_timeout"`). Exit 0 reports `provider: "unproven"` with a
   `provider_reason` code; the delegate's own gate still applies at run time.

A 2xx answer is `provider: "accepted"` (`probe: "provider_accepted"`). It proves that the
provider accepted a read of its model list with that credential at that moment.

| Evidence | Proves | Does not prove |
| --- | --- | --- |
| `argus-delegate --auth-probe` exit 0 with `provider: "accepted"` | The credential gate and CLI check pass, and the provider answered 2xx to a model-list request carrying the credential. | That the account has quota, that the chosen model is allowed, or that a run works: no model was called. |
| Exit 0 with `provider: "unproven"` | The credential gate and CLI check pass. | That the provider accepts the credential (a revoked one passes when no request was possible or the provider answered otherwise). |
| Exit 79 | The provider answered 401 or 403 to the model-list request. | Why: a revoked or expired credential, or a gateway that did not inject for that host and path. The text names both. |
| Exit 124, 64, other, or a probe error | Nothing. | Whether the credential or the CLI is usable. |
| Exit 78 / 127 | No credential was visible to the executor where it ran, or its CLI is missing. | Which side is at fault (lease not applied, stub not mounted, image); the text names both. |
| Offline tests (mocked provider status, local sockets) | The delegate's status mapping, request shape and fail-open paths. | Any real provider, gateway injection, TLS through the gateway, or image. |

## 3.4 The worker's own environment blocks

The native worker reads no reply directive: a turn that ends successfully is a
completion or a question ([worker questions](worker-questions.spec.md)), and the words
`FAIL:` or `FAIL (environment):` change no class. A session that lacks a tool,
credential or service asks with category `assistance`. The worker itself blocks as
`worker_env` when the session cannot be set up (no container context, engine lease or
adapter, an engine or wiring environment error such as untrusted Codex hooks) and on
full session storage. It sends `worker_fail` for a refused no-op completion, too many
questions, a failed turn that no adapter classifies, and a container that fails to start.

**Full session storage.** The native worker blocks an attempt as `worker_env` itself when
the session ran out of space, so it spends no attempt, the work is checkpointed as after
any block, and the environment retry budget (3.2) bounds the loop. The `error` starts with
the volume, its use and what bounds it. It happens when:

- the session scratch is over its limit ([dependency cache](dependency-cache.spec.md) 3.9);
- an attempt ends as `worker_fail` or `session_lost`, or its COMPLETE is refused with
  `deliverable_missing` after the last nudge, while `/tmp` or the disk behind the scratch
  is full: less than a tenth free, or less than 256 MiB on a larger volume. The original
  failure text follows. A nudge sent meanwhile names the full volume, so the session may
  free space and deliver.

Any other reason keeps its class. "No space left on device" in the failure text never
changes the class; the measured use is added to the error.

## 3.5 Text-classifier evidence rule

**A failure class is attributed from evidence the work cannot write: a
structured field, an exit status, or a runner line anchored at the start of
the error.  A wrapper keeps the class it receives and never replaces it with
its own nearest generic category.**

Each classifier that turns engine or process output into a failure class,
provider failure, or stall cause is listed here with the evidence it accepts
and whether the model's or the work's own output can forge it.

| Classifier | Source | Anchoring | Exit code | Forgeable? |
| --- | --- | --- | --- | --- |
| `quota.py classify_quota()` — quota / auth | Provider-level error text; structured JSON `codexErrorInfo`/`code`/`type`; `auth_expired` notices | `_PREFIX` stripped then patterns anchored at `^` via `_fold` → `_PREFIX.sub` + `body` start | No | No — anchored at start after runner prefix |
| `quota.py failure_class()` — provider credential (`provider_auth`) | Runner's error head after the same prefixes: HTTP 401/403, `token_expired`, `credential_rejected`, `auth_rejected`, `auth_missing`, `invalid_api_key`, "not logged in"; acted on only for reason `provider_failure` | `PROVIDER_AUTH_NOTICES.match(head)` — `^` anchored | No | No — only the runner's first line, and never under `worker_fail` |
| `quota.py auth_expired_output()` — expired login | Engine error or stderr tail of a `provider_failure` / `session_lost` while the agent holds an engine lease; the `AUTH_EXPIRED_OUTPUT` table | Search, not anchored; every row names a provider's own expiry wording, except the native worker's `auth_rejected:` head, anchored at `^` | No | Partly: a model can print the words, but the effect is an account block with a notice, never a task failure, and a passed check or accepted run lifts it |
| `quota.py failure_class()` — network | Runner's own error head after `_PREFIX`, `_CHANNEL_STEP`, `_JS_ERROR` stripped | `NETWORK_NOTICES.match(head)` — `^` anchored | No | No — only the runner's first line classifies |
| `sessions/failures.py claude_rate_limit_error()` | SDK `rate_limit` mark on a failed result, or the whole result line | `fullmatch` of the notice | No | No — SDK mark or exact line |
| `sessions/failures.py agy_quota_notice()` — agy quota | The whole short single-line response `Individual quota reached…`, optionally in the `<undelivered_text>` quote | Whole message, anchored at `^` | No | No — a message that merely mentions the words never matches |
| `sessions/failures.py codex_usage_limit_failure()` | Structured `codexErrorInfo`/`code`/`type` field, or runner-prefixed text | `_LIMIT_TEXT` anchored at `^` after `_NOTICE_PREFIX` strip; structured path bypasses text match | No | No — anchored after prefix strip |
| Adapter login refusal (`auth_rejected_text`, `muse_auth_rejected`, `agy_auth_rejected`) | Cursor: stderr and result text of a failed run; custom bridge: failed turn's error; Muse: stdout and stderr of any run; agy: structured error lines, the short 401 response, or `proxy_credential_expired` anywhere in a failed run's output | Mostly search, not anchored | Muse: ignored | Partly: Muse and the searched texts can carry the model's words (Open items) |
| `tasks/expiry.py stall_cause()` | The worker's `LeaseObservation` enums | Structured fields; descriptive only | No | No |
| `runner.py wait()` — OOM kill | Container runtime `docker inspect` structured data: `OOMKilled`, `ExitCode 137`, `Name` | Structured field (3.2.1) | Yes (137 required) | No — only container runtime data |
| `loop.py read_storage()` — full session storage | The worker's own `df -Pk` in the live container when the attempt ends, or its measurement of the scratch directory | Structured fields of the two known mount points | No | Partly: a task can fill its own volume, and the effect is a block that a human lifts, at most 5 times; its words change nothing |

A successful final reply is not classified, apart from the adapters' login and quota
notices above (3.4). `relays/stderr_tail.py classify_log_tail()`, which reads a
provider's limit line in the log tail, has no caller.

# 4. Open Questions

## Open items

- A session cannot state that it failed or that the environment did: no `FAIL:` or
  `FAIL (environment):` reply is read (3.4), so its words never reach `worker_gave_up` or
  `worker_env`, while the integration prompts still tell it to reply `FAIL:`. The log-tail
  limit check that guarded that reply has no caller (3.5). Decide whether to restore the
  directive or remove the instruction.
- `env_guard_missing`: the native worker does not run the command guard check of a
  Claude session image before a claim's session (`workspace/guard.py` has no caller).
  Untrusted Codex hooks block, but as `worker_env`.
- `env_workspace_missing`: the native worker sends no workspace observation.
- Steps after the preflight: a container that fails to start is `worker_fail` (class
  `task`, so `worker_gave_up`) instead of an infrastructure reason, and an unexpected
  exception during preparation ends the worker's claim loop without a step reason.
- The environment retry budget is not checked for the `env_provider_auth` and `env_oom`
  blocks written by a fail (3.2).
- The dashboard's Fleet view shows each failure group's class but not the counts per
  class that the API returns.
- Login-refusal evidence: the Muse match reads the whole output of any run, a successful
  one included, and the Cursor, bridge and agy matches search text that can hold the
  model's words (3.5).
- Executor probe: no claim runs it, and `env_executor_auth` is never sent. Every route is
  `mocked-only` or `unprobed` (3.3.1 evidence matrix); none is `proven`. `--transport-check`
  measures the transport, but no probe session has been measured with it: the one real
  receipt is a worker's own `claude` lease.

## Questions

- Should one `env_repository_*` block hold the project's other ready tasks until
  it is unblocked, or is one cheap preflight per task fine?
- Is blocking on the first `worker_fail` too strict for tasks that would pass on a
  plain retry? Re-check after two weeks against the baseline.
- Is 2 consecutive OOM-killed sessions the right threshold for `env_oom`? It is
  owner policy, kept as a constant (`OOM_PROMOTE_STREAK`). The scope is decided:
  per pool, consecutive outcomes, no time window (3.2.1).

# 5. Constraints

- Single-node, SQLite only; all writes through `Database.write()`, times from
  `tx.now`. No network calls in a write transaction: the worker probes before it
  calls the API.
- Preflight probes are bounded by their timeouts. A read probe that cannot run is an
  `environment` block, not a pass; the write probe blocks only on a refusal (3.3.1).
- No credentials in `error` or log excerpts.
- English only.

# 6. Implementation Consequences

- Core: `FAILURE_CLASS`, `ENV_BLOCK_REASONS`; `transition` unchanged (the service
  picks `BLOCK` or `FAIL`).
- API: `fail` applies 3.2; `claim` honours `retry_at`; `BlockRequest.error`;
  migration `0047`; Fleet `retry_class` and `by_class`; `make openapi`.
- Worker: preflight steps and reasons (`hooks.py before_start`, `workspace/`,
  `integrations/`).
- Dashboard: inbox copy for `env_*`, `worker_env` and `worker_gave_up`; Fleet
  shows each failure group's class.
- Amend [worker lifecycle](worker-lifecycle.spec.md) (the fail and block
  paragraphs). Mark P6 and the preflight half of P2 as specified in the
  [worker efficiency](../drafts/2026-10-24.worker-efficiency.draft.md) draft.
- Tests per layer: one per class action, the backoff schedule and each preflight
  reason.
- Automatic resume (3.2): `fail` and the reaper's `_expire_where` apply the rule
  in the fail transaction (`_auto_resume`); migration
  `0058_events_task_kind.sql` adds the partial index it seeks; the new event
  `task.auto_resumed`. The worker (`loop.py _report_lost`) reports once Docker has
  shown the container gone; it retries a transient error a bounded number of times
  and stops on a `409` or a permanent rejection.
- OOM (3.2.1): migration `0061_oom_streak.sql` adds `tasks.oom_kill` and
  `pools.oom_streak`; `FailRequest.oom_kill`; `env_oom` (`ENV_OOM`) in
  `FAILURE_CLASS` as `environment` and in Fleet `REASONS`, but not in
  `ENV_BLOCK_REASONS`: a worker cannot send it as a block; `PoolHealth.oom_streak`;
  `Task.oom_kill`; the worker's `runner.wait()` reads the exit state and `Name`, and
  the fail carries the fact. The operator smoke is the
  [OOM smoke](../runbooks/2026-10-31.oom-smoke.ref.md) runbook.

## Verification boundary

- Commands:
  - `uv run pytest -q apps/api/tests/test_auto_resume.py apps/api/tests/test_dead_session_recovery.py apps/api/tests/test_stall_causes.py apps/api/tests/test_tasks_service.py`
  - `uv run pytest -q apps/worker/tests/test_failure_reports.py apps/worker/tests/test_runner.py`
    (the native worker's half, with a stub Docker CLI and a fake clock; the OOM fail
    also runs against the real API).
  - `make check` runs the rest.
- Verified, against a disposable SQLite database, a fake clock and the HTTP routes
  through a test client:
  - a crash loop resumes once, then fails with the cause and `auto_resume:
    "no_progress"`;
  - a progress note or a milestone of the claimed attempt earns one more resume;
    heartbeats, live log lines, another task's progress and an earlier attempt's
    progress do not;
  - retry and an operator unblock start a new epoch, a `system` unblock does not;
  - `stalled`, `timeout`, `lease_expired`, the quota fallback and an environment
    block are unchanged;
  - `agent_ended` follows the rule only after `gone` observations held for 90 s
    after the claim, up to the last one; one `gone`, a shorter run, a run broken
    by `running` or by a renewal without an observation, and a run dated before
    the claim do not;
  - concurrent and repeated fails record one `task.auto_resumed`, and a stale or
    lost holder is refused;
  - the error is capped in UTF-8 bytes without splitting a 2-, 3- or 4-byte
    character, and the event carries no error text;
  - `EXPLAIN QUERY PLAN` shows each read is one seek on `events_task_kind`.
  - The worker tests (`test_failure_reports.py`, stub Docker CLI and fake clock) cover
    the gone grace and its reset, a container that cannot be removed, a claim that ends
    during the watch, a container exit against a failed turn in a live one, and a
    refused login.
  - OOM (3.2.1, `apps/api/tests/test_oom_promotion.py`, the worker's
    `test_failure_reports.py` with a stub `docker inspect`): the fact only for
    `OOMKilled` true, exit 137 and the seen container; none for exit 137 alone,
    a kill, a stop, another code, a failed or slow inspect, a foreign container
    or log text; the first OOM keeps 3.2 with and without progress; the second
    on one pool blocks `env_oom` with the accounting above; a non-OOM outcome,
    another pool, a stale fail and the reaper do not promote; unblock and a
    memory change reset, a retry does not; the cap still ends the loop.
- Repository preflight (3.3.1): `apps/worker/tests/test_native_checkout.py`.
- Executor probe (3.3.1):
  `argus-delegate.test.mjs` (`--auth-probe` exit 0/78/127 with nothing run, a `--version`
  that hangs is 124, never ok or 127; with a mocked provider, per executor and account
  kind: 200 accepted, 401 and 403 exit 79, 429, 404, 500 and a network error unproven and
  exit 0; no request for `agent` or a credential held only in a file; the transport
  against local sockets: direct, forward proxy, `NO_PROXY`, timeout, refused CONNECT,
  the proxy userinfo decoded into `Proxy-Authorization` on the CONNECT and forward GET and
  no header without it, a genuine 401 through an authenticated proxy still exit 79; an
  HTTPS GET in TLS inside a CONNECT tunnel to an unresolvable host, trusting only the
  `SSL_CERT_FILE` CA, and through it 200 exit 0 and 401 exit 79).
  `--transport-check` in `argus-delegate.test.mjs` (MOCK, local sockets and a local CA:
  accepted, rejected, gateway denial and an unexpected status through an authenticated
  tunnel; an anonymous proxy, a direct route and `NO_PROXY` send nothing; a refused
  CONNECT and a certificate from another CA send no request; no gateway CA, a two-certificate
  bundle, a timeout and a refused connection are inconclusive; the CLI exits 79, 0 and 69
  with a receipt that holds no secret). The one real receipt is listed in 3.3.1.
  Not verified in a probe session: a real provider's answer, the gateway injecting on the probed host and path (a gateway
  that does not would answer 401 and block), TLS through the real gateway CA, and a real
  image's delegate.
- Not verified: real Docker sessions dying, a real worker host lost mid-claim, the
  text a real revoked Claude, Codex or Muse login prints,
  whether Docker sets `OOMKilled` when a non-init process of the session is
  killed (the [OOM smoke](../runbooks/2026-10-31.oom-smoke.ref.md) checks the
  init case on a disposable container), and any deployed node.
- Accepted as is: the server trusts a `session_lost` from the lease holder (the
  worker's 90 s check is the confirmation; a fenced worker can only spend its
  own attempt), and the rule's reads are separate `LIMIT 1` seeks rather than
  one combined query.
