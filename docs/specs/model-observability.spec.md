---
status: implemented
created: 2026-10-21
updated: 2026-12-11
---

# Model observability

# 1. Purpose and Scope

Answer, for every task, **which model really ran** and **why that one**, in two
layers that are never merged:

- **harness**: the NanoClaw agent runtime (`runtime`, `engine`);
- **delegate**: the CLI implementer run by `argus-delegate`
  (`executor`: `claude | codex | opencode | agent | copilot`).

Per execution Argus stores the layer, runtime, engine or executor, provider,
requested model, configured model, observed model with its **evidence**,
timestamps and correlation ids (task, attempt, delegation id, account id, usage
`run_key`, policy revision). Per decision it stores a durable **timeline**:
initial selection, alternatives considered, coded reason, from/to, outcome.

Readable by any valid token, like every task read. Written only by the agent
holding the lease of the attempt. Phase 1 shipped the API; phase 2 adds the
producers (the NanoClaw channel for the harness, `argus-delegate` relayed
through it for the delegate) and the dashboard views.

# 2. Non-Goals

- No change to selection priorities, [model policies](model-selection.spec.md),
  provider or model pinning, or isolation.
- No inference: an observed model is never derived from pool config, policy,
  lease or argv.
- No prompts, model reasoning, tokens or credentials are stored.
- No new telemetry channel for usage, milestones or artifacts; they are reused.
- No edit or delete of history through the API.

# 3. Decisions Made

## 3.1 Evidence rule

- `observed_model` is set only with `evidence` in `reported_by_runtime |
  cli_output | provider_response`. Otherwise it is `null` with evidence
  `not_reported`: explicit unknown. The database enforces the pairing.
- A run with no observed model says why in `evidence_reason`, only with
  `not_reported`: `engine_output_has_no_model` (the run ended and its output
  named none), `executor_not_verified` (delegate CLI that prints no verified
  served model), `engine_not_verified` (harness engine other than Claude, or an
  unknown one), `run_not_started` (blocked before the model started). It is
  `null` while the run may still report one, and on records that predate it. An
  observation clears it; a stored reason is history like any other value.
- `requested_model` (asked for) and `configured_model` (what the runtime was
  configured with) are separate facts and never stand in for `observed_model`.
- An observed model needs a run that started: it is refused for state
  `selected`, or when `started_at` is null. A failure before the model started
  has `started_at = null`, an `error_code` and no observation.
- Unknown is not zero: an execution without a matching account usage row has
  `usage: null`; a `not_reported` usage row keeps null token and cost fields.

## 3.2 Executions

An execution is one harness session or one delegation attempt. The producer
chooses `key` (unique per task) so that re-sending a report is safe:

- Records are append-only. A re-sent key may fill a gap or advance the state
  (`selected` < `running` < terminal); it never rewrites a stored value.
  A different non-empty value gives `409 execution_conflict`; so does a second,
  different terminal state, or a key from another attempt.
- Arguments Argus assigns itself (`started_at` on first `running`, `ended_at`
  on a terminal state) fill a gap only; a resend does not move them.
- `resumed_from` names an earlier execution of the task (resume).
- Every delegation, retry, resume and failure stays listed.

## 3.3 Selections (timeline)

Kinds: `initial`, `account_switch` (same model), `model_switch`,
`provider_switch`, `executor_switch`, `retry_no_fallback`. A kind states what
changed and is validated against the reported from/to values: a
`model_switch` needs different models; an `account_switch` needs different
accounts and cannot change model, provider or executor. An account-only switch
therefore can never be labelled a model switch.

- `reason_code`: `priority | availability | compatibility | context | quota |
  error | policy`, plus a short `explanation` (sanitised, max 300 chars). The
  harness selection carries no experiment arm marker: the
  [single-layer experiment](single-layer-experiment.spec.md) was superseded and removed.
- `alternatives` (max 10): considered options by identifier, with the code for
  why each was not chosen.
- `policy_revision` (the model-policy snapshot hash) and `execution_key`
  correlate a decision with its run; `outcome` is `unknown | succeeded |
  failed | abandoned`.
- **Argus records account switches itself.** On an account failover
  ([account selection](account-selection.spec.md)) it adds a harness selection
  with key `argus:account:<attempt>:<n>`: `account_switch` when the provider is
  unchanged, `provider_switch` otherwise. It knows accounts and providers, not
  models, so the model fields stay null.

## 3.4 Surface

- `POST /api/tasks/{id}/models` (agent token, lease-fenced: stale attempt,
  non-assignee or finished task give 409; other roles 403): body
  `{attempt, executions[], selections[]}`; returns the full trace.
- `GET /api/tasks/{id}/models` (any token): `{task_id, summary, executions,
  timeline}`, oldest first.
- `Task.models` and the `view=detail` task list items (REST and MCP `list_tasks`,
  `get_tasks`) carry the compact `ModelsSummary` (`harness`, `delegate` latest-run view, `executions`,
  `switches`, and `used`: each distinct layer/tool/model, at most 8, oldest
  first, the model being the observed one when reported, else the configured,
  else the requested one, with `observed` saying which); a layer with no report
  is `null`. Old tasks show nulls, an empty `used` and zeros-as-counts only.
- Executions and selections read back with the account's display name
  (`account_name`, `from_account_name`, `to_account_name`) next to its id.
- `GET /api/agents/{id}/models`: the agent's `current` model per layer and its
  `history` of executions (newest first, max 50) with evidence.
- MCP: `report_task_models` (agents), `get_task_models` and
  `get_agent_models` (any token).
- Events on the task: `task.model_execution` and `task.model_selection`,
  published once per change, carrying ids, layer, kind or state, models,
  evidence and revision; never the explanation.

## 3.5 Sanitisation and limits

- Identifiers (keys, ids, provider, models) are format-checked; one that looks
  like a credential is rejected, and the 422 does not echo it.
- Free text is whitespace-collapsed, credential-shaped parts (bearer/basic,
  `key=value` secrets, `sk-`/`ghp-`/`xox` tokens, JWTs, AWS keys, URL userinfo,
  long opaque strings) become `[redacted]`, then it is truncated.
- At most 20 records per request and 200 executions and 200 selections per
  task (`422 too_many_records`).

## 3.6 Producers (phase 2)

The agent container holds no Argus token, so it never posts. The NanoClaw
channel on the host, which holds the agent token and the leases, reports both
layers for the attempt it holds; every post is lease-fenced by the API and
best effort (a refused or failed report never fails the task).

- **Harness.** One execution per harness session of the attempt, key
  `nanoclaw:<attempt>:<n>` (`n` counts sessions within the attempt): runtime
  `nanoclaw`, `engine` the harness the leased account selected, the account's
  `provider` and `account_id`, `requested_model` / `configured_model` /
  `policy_revision` from the pinned harness model policy. It is posted
  `running` when the task is handed to the agent and ends before the reply is
  sent to Argus: `succeeded` on COMPLETE or ASK, `failed` on FAIL
  (`agent_failed`) or a provider failure notice (`quota` when the account was
  exhausted, else `provider_failure`). After an account failover the task is
  resent on a new session with `resumed_from` the previous one; Argus itself
  records the `account_switch` / `provider_switch` (3.3). The first session of
  an attempt carries an `initial` selection (reason `policy`, the model chain
  position); when the harness chain moved on because of earlier failures or
  review it is a `model_switch` (reason `error`) from the previous chain model,
  or `retry_no_fallback` when the chain has no other model. The model that
  served the session is taken only from the engine's own output: the harness
  usage records the host already relays ([account usage](account-usage.spec.md) 3.9) carry the
  Claude Agent SDK result's `modelUsage` model, which sets `observed_model` with
  evidence `reported_by_runtime` when the session ends. Codex records carry the
  configured model, which is not evidence, so they leave `not_reported`
  (`engine_not_verified`); a Claude session without such a record is
  `engine_output_has_no_model`.
- **Delegate.** Every `argus-delegate` model attempt is one execution, key
  `dlg:<hash of run_key>`, `delegation_id` the invocation's id, `run_key` the
  account usage key: runtime `argus-delegate`, the `executor`, the executor
  account's `provider`, `requested_model` (the chain head or the override),
  `configured_model` (what was passed to the CLI; null is the CLI default),
  `policy_revision`. It is written `running` when the CLI is spawned and
  terminal when it exits (`succeeded`, `failed` with `timeout`, `exit_<n>`,
  `is_error`, `empty_result` or `empty_stdout`, `cancelled` when interrupted).
  A run blocked before the CLI started (`cwd_not_allowed`, `auth_missing`,
  `not_installed`) is `failed` with `started_at` null. Each execution has a
  selection: `initial` for model attempt 1, else `model_switch` (from the
  previous chain model, reason `error`, the fallback reason as explanation) or
  `retry_no_fallback`; its outcome is set when the run ends.
- **Observed model.** Only from what the CLI printed: Claude's
  `stream-json` `system/init` event `model` (else the dominant `modelUsage`
  entry of the result), evidence `cli_output`. Codex, Cursor `agent` and
  OpenCode outputs carry no verified model field, and Copilot's output has none
  verified either (its model is passed explicitly with `--model`): `not_reported`
  with `executor_not_verified`.
- **Relay.** The delegate appends one JSON line `{v, task_id, attempt, at,
  models: {executions, selections}, usage?}` to the live log relay file
  ([task live log](task-live-log.spec.md) 3.7) next to its log records; a
  record without `lines` is not a log record. The channel takes only records
  of the task and attempt it holds, only `delegate`-layer entries, at most 20
  of each, sets `account_id` / `to_account_id` to the executor account it
  leased itself (a container cannot name another account), posts
  `POST /api/tasks/{id}/models`, then the usage (`role` executor, the same
  `run_key`) to `POST /api/accounts/{that account}/usage`. The relay is
  drained before COMPLETE, FAIL or ASK, so the last run is recorded while the
  lease still holds.

## 3.7 Dashboard

- Task cards show one chip per `used` entry (`claude · sonnet-5-5`,
  `cursor · composer-2.5`); a configured-only model is marked as such, an
  unknown model reads `?`.
- The task drawer has a **Models** section from `GET /api/tasks/{id}/models`:
  per attempt, the executions (layer harness or executor, engine/executor,
  configured and observed model with evidence, account name, state, start,
  end, tokens and cost) and the selections (kind, reason, from → to, outcome,
  time). Nothing reported reads "No model reports".
- The agent drawer shows its current model per layer and its recent runs from
  `GET /api/agents/{id}/models`.
- The dashboard token is a manager token: these reads are global (the worker
  read scope does not apply).

## 3.8 Serving account (selection evidence)

`Task.serving_account` names the engine account **Argus selected** for the latest
attempt. It is selection evidence (`evidence: "leased"`), not proof the provider
served the run: what the provider reported stays separate, in `observed_model` and
`observed_evidence` (the harness execution of that attempt, `not_reported` when
none; see 3.1). Usage rows (`account_usage`) are self-reported and never feed it.

- **Record.** `attempt_accounts` (migrations `0106`, `0107`) is append-only: one row
  per engine lease taken for an attempt, written in the write transaction that takes
  the lease (`accounts.lease`) or claims with a held or chain lease. It is unique per
  attempt snapshot and lease, so an agent's held lease serving a second task, or a
  second attempt of one task, records a row for each; a record is never found through
  another attempt's. It holds task, attempt, lease id, account id and name, provider,
  `role`, `leased_at`, `released_at`, `release_reason` and `configured_model` (the
  task's harness pin, else the custom account's engine model; never a worker report).
  Ids, names and provider only: no config, host or credential. A failover or re-lease
  appends a row; a database trigger closes the open rows of a lease when it ends
  (release, replacement, route advance), so `released_at` is when the lease ended, not
  when one task stopped using it, and no release path can erase or rewrite a row.
- **Voided claims.** A claim voided by the runtime prepare step (no executor started,
  the attempt number is handed back) drops its attempt snapshot. Its records stay as
  selection evidence of what Argus leased, detached from any attempt
  (`task_attempt_id` NULL, `ON DELETE SET NULL`), so no read shows them and the
  re-claim of that attempt number records its own lease afresh. They are not proof the
  provider served anything.
- **Why a table, not `model_selections`.** That timeline is written by the lease
  holder or on switches, models are optional there, and it has no lease key or
  release. A lease-keyed row is exact, cannot be forged by a worker report, and
  survives account deletion (no foreign key to `accounts`).
- **Read.** While the task is `claimed` and the agent holds the lease: the live
  lease (`source: "lease"`) when the attempt's own latest record names it, or in the
  claim response, before the attempt row exists. An agent shares one engine lease
  across its claims, so a lease replaced while it worked on another claim, or an
  attempt with no record (the `0106` schema could suppress one for a held lease, and
  `0107` cannot rebuild it), is not read as the live lease. Otherwise the latest
  record of the latest attempt (`source: "attempt"`, with `attempt`, `leased_at`,
  `released_at`, `release_reason`). `null` means unknown: no lease was taken for that
  attempt, or no record attributes one. Nothing is backfilled or inferred from usage,
  the task's pin, later leases or the current account, and a new attempt does not
  show the previous one's account.
- **Scope.** The field is part of the task read, so it has the task read's scope
  (a worker reads only tasks it leased).

# 4. Open Questions

- Codex, Cursor and OpenCode: once a real output sample shows a model field,
  their observation can move from `not_reported` to `cli_output`.
- Whether cost view should group by observed model once producers report it.

# 5. Constraints

- Single node, SQLite, no new service. Writes go through `Database.write()`,
  time is `tx.now`, no network inside the transaction.
- Migrations keep every existing row (`0107` rebuilds `attempt_accounts` copying them
  unchanged); tasks created before them keep working with unknown values.
- Authorization matches existing endpoints: reads for any token, writes for the
  lease holder.

# 6. Implementation Consequences

- Migration `0029_model_trace.sql` (`model_executions`, `model_selections`);
  `0106_attempt_accounts.sql` (`attempt_accounts`, 3.8).
- Core `argus_core/model_trace.py`; API `argus_api/modeltrace/` (service and
  routes), `Task.models`, `GET /api/agents/{id}/models`, the account failover
  hook and three MCP tools. Regenerated `openapi.json` and `schema.d.ts`.
- Phase 2: `ModelsSummary.used` and account names on reads (no migration);
  `argus-delegate` writes model records to the relay file
  (`engines/argus-delegate.mjs`, `engines/livelog.mjs`); the channel posts
  them and its own harness executions (`argus.ts`); dashboard chips, the task
  drawer timeline and the agent drawer models. Regenerated `openapi.json` and
  `schema.d.ts`. The channel change needs a NanoClaw reinstall; the delegate
  change a new agent image.

## Verification boundary

- Commands:
  - `uv run pytest -q -p no:cacheprovider packages/core/tests/test_model_trace.py apps/api/tests/test_model_trace.py`
  - `make test` runs the whole Python and Node suite.
- Verified: unit and fake-API level only: model trace parsing and the models summary against recorded fixtures and an in-memory database.
- Not verified: traces from real harness CLIs and real inference, and the NanoClaw channel and delegate changes on a real node (they need a reinstall and a new agent image); the dashboard drawer in a real browser; production.
