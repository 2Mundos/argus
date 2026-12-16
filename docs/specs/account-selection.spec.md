---
status: implemented
created: 2026-10-20
updated: 2026-12-16
---

# Global account selection

# 1. Purpose and Scope

Which provider account a worker leases is decided **globally, by priority and
actual availability**, never by a provider list configured on a pool or a worker.
Scope: the lease and exhaustion-fallback ranking in `apps/api`, the pool/worker
configuration that used to carry provider lists, the engine router, and the
NanoClaw channel (engine and executor leases, model policy, `argus-delegate`).
Builds on [worker lifecycle 3.9](worker-lifecycle.spec.md); supersedes its
provider-order wording and the Codex-primary lease order of
[Codex accounts](codex-accounts.spec.md).

# 2. Non-Goals

No new quota model, no priority editing UI, no provider-specific scoring, no
preemption of running work, and no change to credential storage, OneCLI secret
isolation or sandbox/TLS restrictions.

# 3. Decisions Made

- **Custom accounts rank like any other.** A `custom` account
  ([custom accounts](custom-accounts.spec.md), [custom harness](custom-harness.spec.md))
  is leased for `engine` or `executor` when the runtime lists `custom` in
  `runtime_providers`; the lease carries `settings`
  for the role. An HTTP 402/429 from its endpoint is quota (same failover path, no
  attempt consumed).

- **One global ranking.** A lease (`POST /api/accounts/lease`, MCP
  `lease_account`) considers every usable model account and picks by
  `priority` descending, then fewest active leases, then provider, name and id,
  so ties are deterministic. Usable means: not `disabled`, not `exhausted`
  before its reset (an exhausted account past its reset counts and is recovered
  on lease), a credential present in the secret store (a missing one disables
  the account and the next candidate is tried), and below `max_leases`.
  Cloud accounts rank before the `local` one, except for a `trivial` task, which
  prefers `local` and falls back to the cloud in the same call
  ([task difficulty](task-difficulty.spec.md)).
  Slot accounting stays atomic in the one write transaction.
- **Eligibility is technical, never preference.** Forge (`gitea`, `github`)
  tokens are not accounts ([forge integrations](forge-integrations.spec.md)); a
  moved one is never leased; executor-only providers (`cursor`) cannot be a harness (`engine`
  role); retired providers (`copilot`, [Copilot accounts](copilot-accounts.spec.md))
  stay stored, listed and deletable, but are never leased for any role
  (`NEVER_LEASED_PROVIDERS`). The lease request may carry `runtime_providers`: what the leasing
  runtime can technically apply (for NanoClaw, the providers with a vault
  mapping; engines exclude executor-only ones). It is required and non-empty
  for credential delivery, and narrows eligibility, never orders it. The optional
  `credential_kinds` (`api_key`, `subscription`) narrows the same way. The
  built-in orchestrator sends `["api_key"]` so it never receives a credential
  issued to a CLI ([built-in orchestrator](builtin-orchestrator.spec.md) 3.4). The
  old `providers` field is accepted and ignored. Every credential-bearing lease is
  bound to `task_id` and `attempt` and requires that task to be currently claimed
  by the caller with an unexpired lease. The one exception is the internal
  orchestrator's engine: an agent of the system pool may omit both (only for
  `role: engine`) on the lease, `exhausted` and `auth-rejected`, since it runs
  conversations, not tasks
  ([internal orchestrator](internal-orchestrator.spec.md) 3.1); any other caller
  gets `422`. NanoClaw claims first, then leases and
  applies the engine credential; it does not fetch credentials while idle. An
  operator release of the task ([worker lifecycle](worker-lifecycle.spec.md) 3.3)
  ends the holder's account leases (`task_released`) unless it holds another
  claim, and the released pair fails every one of these checks with `409`.
- **Exhaustion and recovery use the same ranking.** After
  `POST /accounts/{id}/exhausted` the remaining usable accounts are ranked
  globally; the previous provider gets no preference. The response contains
  next-account metadata only, never a credential; the worker obtains the secret
  through the task-bound lease endpoint. A recovered or newly added
  higher-priority account is considered by the **next lease**; a held lease is
  never preempted. The NanoClaw channel re-evaluates accounts only for a claimed
  task (at most once a minute) and rotates (OneCLI secret, harness, stopped
  containers) only when Argus returns a different account.
- **Pool and worker provider lists are retired.** `nanoclaw.account_providers`,
  `nanoclaw.executor_providers`, `ARGUS_NANOCLAW_ACCOUNT_PROVIDERS`,
  `ARGUS_NANOCLAW_EXECUTOR_PROVIDERS`, `ARGUS_ACCOUNT_PROVIDERS` and
  `ARGUS_EXECUTOR_PROVIDERS` no longer exist in the schema, REST/MCP or the
  provisioning scripts. Persisted pools that still carry the keys have them
  dropped when read; a worker that still has the env set logs a warning and
  ignores the values (the legacy `ARGUS_ACCOUNT_PROVIDERS` only counts as
  "account leasing on"). Account leasing in NanoClaw is on whenever `ONECLI_URL`
  is set, which the fleet always does.
- **Engine, executor and model policy follow the leased account.** The channel
  selects the harness from the engine account's provider. The executor lease is
  the best usable account for a delegated CLI across all runtime-supported
  providers; native providers share the engine's account, while a custom executor
  always requires its own issued executor lease and role-scoped secrets, even
  beside a custom engine. The channel asks with `reuse_held` for native accounts: if
  the best executor is the account the worker already holds as its engine (even
  at `max_leases`), Argus returns that engine lease unchanged, no second row and
  no extra slot, so a lower-priority executor (say Codex 0 beside a full Claude
  100) never displaces the engine-backed CLI. Proven contract: capacity counts
  rows, a separate executor lease of the same account still takes its own slot
  (the default without `reuse_held`). A named executor pin narrows the request to
  that executor's provider only ([task models](task-models.spec.md) 3.2). The task text names the preferred
  `EXECUTOR` (claude | codex | agent) of the executor lease actually held (the
  engine's own account when none is: native reuse); the selected lease is
  authoritative over engine kind or task complexity, a local/custom engine with no
  executor lease has none (capacity or missing account, distinct from invalid
  credentials), and an executor pin still wins. A harness pin
  (`harness_model`, `harness_account`) is only a preference: it holds while its
  provider or account is usable and otherwise falls back to the other allowed
  engine providers with the policy's default model, recorded as a model switch
  ([task models](task-models.spec.md) 3.2-3.4). `argus-delegate`
  reports `preferred_executor` and `matches_preferred`; it never
  switches executor itself. The model-policy snapshot pinned for
  each task carries `engine`, `account_provider` and `executor_account_provider`
  (no account secret), `argus-delegate` reports them, and a policy without a
  harness chain for the selected engine fails the task instead of keeping the
  previous engine's model.
- **Engine router.** `POST /engines/route` and the local-run escalation target
  choose the usable harness engine whose best **leasable** account has the
  highest priority (ties: engine id). `AccountsSummary` keeps the lifecycle
  counts (`available`, `exhausted`, `disabled`) and adds `busy` (available but at
  `max_leases`), `no_credential` (available but the secret is missing; computed
  read-only, nothing repaired or returned), `leasable` and `best_priority` over
  the leasable ones. A full top-priority account therefore does not win a route
  that the real lease would give a free lower one; releasing a slot restores it.
  Codex is no longer primary and Claude no longer the fixed executor; the
  executor is advisory and named only when it differs from the engine.

- **Claude subscription auth across Claude Code's tool boundary.** Claude Code
  removes `CLAUDE_CODE_OAUTH_TOKEN` from the environment of every process its
  Bash tool starts (verified on 2.1.296 against a local mock API: the CLI itself
  authenticates with it, its tool subprocess sees it `absent`, while
  `ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN`, proxy and CA variables stay). So
  `argus-delegate claude` run from the primary's Bash tool saw no credential and
  exited 78 even though the gateway serves the account. Fix, with no real token
  anywhere in the worker: the trusted host, which holds OneCLI's container config
  for the agent group, writes a read-only stub
  `/home/node/.config/argus/claude-gateway.json` (`version`, `provider`,
  `variable`, `sentinel`, `proxy` as `host:port` without credentials, `ca`) **only
  when OneCLI issued a `CLAUDE_CODE_OAUTH_TOKEN` sentinel for that group** (an
  Anthropic account is assigned), the value passes the sentinel rule (opaque, no
  whitespace, ≤256 chars; a `sk-ant-…` or >120-char value must name itself a
  placeholder), a proxy and CA path are present and the API is not redirected
  (`ANTHROPIC_BASE_URL`/`ANTHROPIC_UNIX_SOCKET`). `argus-delegate claude`, only
  when it has no credential variable of its own, restores the variable for its
  `claude` child after checking the stub (regular, small, not other-writable,
  exact keys), the sentinel rule, that its `HTTPS_PROXY` is the recorded gateway
  address, and that a CA file exists; any doubt leaves the environment as is and
  the run fails `auth_missing` with a `gateway_stub` reason code. `authStatus`
  stays strict, the stub path is fixed, nothing else is exported, the report gets
  `auth_source: gateway_sentinel`, and no executor, model, sandbox or TLS setting
  changes. No assignment, no stub.

- **Credential rotation.** An agent may update a credential only while it holds
  that account lease **and** the live claim named by the `task_id` and `attempt`
  in the request (both required for agents; checked like a lease: claimed by the
  caller, current attempt, unexpired). A lease that outlived its claim cannot
  write. Missing `task_id`/`attempt` is `422`; a stale, foreign or expired claim
  is `409`; no lease on the account is `403`. The new document must keep the
  provider credential kind and nested document structure, and a `gitea` rotation
  must keep its `username` (`422` otherwise). The stored secret is untouched on
  any refusal. The claim is checked before the secret store write, not inside
  one transaction (the store does I/O), so a claim that ends in that short
  window can still land one write for the credential the agent already held. Admin renewal remains the
  operator path for changing kind or identity and needs neither.
- **Claim reserves the account.** `POST /tasks/claim` from an agent that holds no
  engine lease and declares `runtime_providers` takes a task only when the account
  selection can lease it now (same narrowing, pin, ranking and credential test as
  `/accounts/lease`), and leases it in the claim's own transaction. The response
  carries the lease as `engine_lease`, which the worker applies instead of calling
  `/accounts/lease`. An agent that already holds an engine lease keeps it and
  claims as before; a task nobody can lease stays `ready` or waits as
  `awaiting_quota`, and no attempt is spent.
- **Quota failover (3.6).** A provider quota never costs an attempt.
  - *Server path.* A task `FAIL` with reason `provider_failure` whose error is a
    quota notice for the engine lease's provider (the one pattern set in
    `argus_core.quota`: Claude `Rate limit …` / `Out of credits`, Codex
    `usage_limit_reached`, `insufficient_quota`, usage-limit sentences) is not a
    failure: Argus marks the holder's engine account exhausted (until the parsed
    reset, else the cooldown; an existing later mark is never shortened),
    releases the lease, and puts the task back to
    `ready` on the **same attempt** with `failures` unchanged when a next
    account exists (ending that attempt so the next claim leases afresh; no
    mid-attempt credential swap). With no account left, a `steer`-capable
    assignee pauses in place (`pause_reason = 'quota'`, claim and lease held;
    [session continuity](session-continuity.spec.md) 3.2); others become
    `blocked` / `awaiting_quota`. A claim still bumps `attempt`
    (that is how stale writers are fenced), but the attempt is "not consumed":
    `max_attempts` counts `failures`, which a quota pause never touches. It is
    fenced on owner and attempt (an expired lease is accepted, as for `fail`); a
    repeat or a stale report is refused (409) and changes nothing, so it is
    idempotent. The same fence now guards `POST /accounts/{id}/exhausted` with
    `task_id`/`attempt`. The pattern set is mirrored in
    `integrations/nanoclaw/argus-accounts.ts` and both are tested against
    `packages/core/tests/fixtures/quota-notices.json`.
  - *Awaiting quota / pause in place.* `blocked` with `block_reason=awaiting_quota`
    remains for non-`steer` workers and for claim-time parking when nobody can
    lease (rows with the old `no_account` value are still read the same way).
    `Task.refill_at` is the earliest `exhausted_until` of the accounts that would
    serve it (or, on a claimed quota pause, of `pause_account_id`), derived on
    read. `recover()` (reaper), a new or re-enabled account and a secrets reload
    clear `awaiting_quota` back to `ready` and wake `pause_reason = 'quota'`
    claims with an internal resume steer. A `ready` task nobody can lease for is
    also marked: the channel calls `POST /accounts/awaiting-quota` (capabilities,
    runtime providers) when its lease fails with `no_account`; the endpoint
    refuses (409 `account_available`) while any account is usable, and only
    blocks tasks that worker could claim. A harness pin does not narrow this: a
    task parks only when every provider its `account_providers` allows is
    exhausted or leased out, not when only the pinned one is
    ([task models](task-models.spec.md) 3.2).
  - *Claim gate and waking (2026-10-21).* Leases are bound to a claim, so a
    worker claims first; Argus therefore gates the claim itself. With
    `runtime_providers` and a fleet that manages model accounts, a task (restricted
    or not) is handed only to a caller that already holds an engine lease of a
    provider the task allows, or when such an account has a free lease slot. A task
    nobody can serve now (no free slot and no idle agent holding a fitting lease)
    is parked as `awaiting_quota` by the claim, without bumping `attempt`; one an
    idle holder elsewhere can serve stays `ready` for it. A `FAIL` with reason
    `quota` (the channel's "no usable provider account" give-back) parks the task
    the same way instead of requeueing it, so it no longer bounces between agents
    that cannot lease. Waking (`tasks.wake_waiting`) runs when a lease is released
    (task done, agent lost or recycled, explicit release; not when a lease is only
    replaced) and on every account change listed above. It wakes, highest priority
    first, at most as many waiting tasks as the usable engine accounts can serve
    now: free lease slots plus idle holders, per account, cloud before local, each
    task taking a slot of an account its `account_providers` allow (an account
    without `max_leases` wakes all that fit). The rest keep waiting; none spends a
    failure. The gate and waking honour a harness pin as a preference: the pinned
    provider (or account) while it is usable, the other allowed providers when it
    is not ([task models](task-models.spec.md) 3.2). The same preferred-then-
    fallback set applies to the lease, `exhausted` and `fail_task` candidates.
  - *Capacity counts only providers a live worker runs (2026-10-21).* Each claim
    records the caller's `runtime_providers` on its agent row (migration `0034`).
    Capacity (claim parking, `FAIL` quota parking and waking) counts an account only
    when some `active` agent declared its provider: a free `custom` account no worker
    runs is no capacity, so tasks park as `awaiting_quota` instead of sitting
    `ready` that nobody can take. Lost, gone and draining agents do not count. A
    claim whose runtime adds a provider no live agent declared before wakes the
    waiting tasks (bounded as above) before choosing. With no declarations at all
    (older workers) every provider counts, as before.
  - *Channel.* When a run ends, the channel treats as exhaustion: a quota notice,
    a structured `providerFailure` `{provider:"claude", kind:"rate_limit",
    resets_at?}` (anthropic account; fixed reason, never raw text), or the generic
    "The agent run failed" notice plus a `Rate limit [..] (resets ..)` or
    `You've hit your session|usage|weekly limit · resets ..` line in the agent log
    tail. The log is read through the optional `agentLogTail` hook of the channel
    config; the NanoClaw host does not provide it (the channel has no handle on
    the agent's log, and the runner already emits the structured field), so it
    gets the notice and structured cases.
    Next to the `rate_limit` branch, a structured `providerFailure
    {provider:"claude", kind:"auth_expired"}` on an `anthropic` account, mapped
    from `assistant.error === "authentication_failed"`, records
    `account.auth_rejected` for that account. It does not exhaust the account (no
    cooldown); the reason is fixed, never raw text. Live emission of that SDK
    value is unverified (see the Claude accounts spec, §3).
  - *Runner.* The NanoClaw agent runner, as `install.sh` patches it, turns a
    failed Claude turn whose result is exactly one
    `^You('|’)ve hit your (session|usage|weekly) limit · resets .+$` line, or
    that the SDK marked `rate_limit`, into that structured `providerFailure`
    (`resets_at` only for a UTC clock time) with the generic notice text; no
    other upstream text reaches the channel. The pinned runner has no
    `providerFailure` plumbing; the patch adds the content field, the classifier
    and the notice carrying it, so the signal does not depend on add-codex. The patch asserts its anchors in
    NanoClaw's code, so upstream drift stops the install. On exhaustion it reports the account,
    leases the next one, recycles the runtime and resends the task on the same
    attempt, and it does not report a failure. If Argus itself recognised a
    quota notice on `/fail` and switched the account, the channel drops its stale
    account and recycles when it re-leases.
  - *Codex usage limit.* The Codex app-server answers a spent plan with a
    structured error (`codexErrorInfo` `usageLimitExceeded`, `usage_limit_exceeded`)
    and the text `You've hit your usage limit. Upgrade to Plus … or try again at
    <date>.` (ASCII `'` or typographic `’`, optionally `Error:`-prefixed). It is a
    quota like Claude's: the runner overlay `codex-usage-limit.ts` turns it into
    `providerFailure {provider:"codex", kind:"rate_limit", notice?, reset_text?}`,
    the channel and `argus_core.quota` classify the plain text and structured
    JSON the same way (one shared fixture), and the *engine* account of that
    provider is exhausted, never the executor's.
  - *Reset provenance.* The reset is the provider's text. A time is kept only
    when it carries a zone (`Z`, an offset, or `(UTC)`); a zoneless date is never
    given a zone. The report carries `reset_status` (`stated` | `ambiguous` |
    `absent`) and, when ambiguous, `reset_text` (the provider's words, bounded).
    Without a stated time the account rests for the Argus cooldown and the
    event says `until_kind: cooldown`; with one, `stated`. The raw notice is
    kept sanitized (one line, bearer-like tokens and URL query strings dropped,
    bounded; the folded text is capped at a small multiple of that limit before
    redaction) beside a `reason_code`: `quota_exhausted`, or `auth_expired` for
    an expired login, which rotates the same way. `failure_class` on the Task
    separates `quota_exhausted`, `auth_expired`, `network_unavailable`,
    `runtime_switch_failed` and `implementation`; only the first two rotate and
    only `implementation`/network failures follow the normal attempt policy.
    `network_unavailable` needs the notice itself to start with a network
    error, after the runner's prefix, the channel's `<step> failed:` and a
    JavaScript error name; the same words later in the text (the work's own
    "Tests timed out", a log excerpt) are `implementation`.
  - *One eligibility rule.* `accounts/eligibility.py` `engine_pool` is the only
    reader of "is any engine account usable": the claim gate, `awaiting_quota`,
    `refill_at`, `release_waiting_tasks`, the overview and the engine catalog
    (`usable`) all agree. An account whose provider is executor-only (Cursor) or
    a moved forge provider is not engine capacity, so a usable executor never
    hides an exhausted engine pool. An account with a lease block
    ([account usage](account-usage.spec.md) 3.3) is in neither count, ranking nor
    claim gate, like a disabled one.
  - *Safe boundary.* Rotation happens only with the old runtime stopped before
    the new writer: the switch is a lease bound to the live claim, never made in
    `/exhausted` or `/fail`: the channel leases at the next claim, recycles the
    runtime (confirmed exit), applies the account, and only then resends the task
    (`failures` unchanged), reporting `POST /engines/selected` with
    `task_id`/`attempt` to close the trail (`apply: applied`). If the
    runtime cannot be stopped the channel posts `POST /tasks/{id}/fail`
    `reason=runtime_switch_failed` (not a quota notice, so the old account's
    text is not re-judged against the new lease): Argus releases the engine
    lease, records `account.switch_failed`, and blocks the task with
    `block_reason=runtime_switch_failed` and `failover.apply=failed`. No
    attempt is spent, nothing is lost: the claim, checkout and WIP stay, and the
    channel recycles before it claims again.
  - *Already exhausted.* A claim by an agent whose engine lease sits on an
    exhausted (reset ahead) or disabled account is refused `409
    lease_account_unusable`; the channel drops that account, re-leases and
    recycles the runtime, so a live runtime cannot keep accepting tasks on a
    spent credential.
  - *Trail.* Each switch is one `Failover` (task, attempt): `from_account`,
    `to_account`, `reason` (sanitized), `reason_code`, `reset_status`,
    `reset_text`, `reset_at`, `source` (`structured` | `notice` | `log`),
    `outcome` (`switched` | `awaiting_quota` | `switch_failed`), `apply`
    (`pending` | `applied` | `failed` | `not_needed`), `apply_error`, `applied_at`,
    derived on read from `account.failover`, `account.switch_applied` and
    `account.switch_failed` events. Never credentials or prompts.
  - *Dynamic priority.* Exhausted accounts are out of the ranking until
    `exhausted_until`; an `exhausted` account past its reset is recovered on lease,
    never demoted. There is no priority editing.
  - *Visibility.* Every switch logs `account_failover {from,to,reason,task_id,
    attempt}` on the API and the channel and records an `account.failover` event
    (subject: the task; data `from`, `to`, `reason`, `attempt`). The Task view
    adds `serving_account` (id, name, provider; kept after the lease is released, see [model observability](model-observability.spec.md) 3.8), `failover` (`from_account`,
    `to_account`, `reason`, `at`, `attempt`) and `refill_at`, all derived from
    accounts, leases and events; the dashboard task detail shows them with the
    literal reason. Names only, never credentials.
  - *Exclusivity.* Unchanged and tested under concurrency: one lease per agent
    and role, a task is claimed by one agent, and `max_leases` holds.
- **Who reports exhaustion.** `POST /accounts/{id}/exhausted` takes the **agent
  token of the engine that holds the lease**: the NanoClaw channel runs in the
  host, registered as an agent, and reports with its own token (it also matches
  the lease holder, `not_leased` otherwise). Admin tokens get 403 and an unknown,
  revoked or ended agent's token gets 401 by design; a channel whose agent was
  ended (lost, left, re-registered) must re-register for a fresh token. Nothing in `authenticate` expires a live
  agent's token, so a 401 here means a stale registration, not a bug.
- **Claude's own wording counts.** The channel and the API (`quota.py`, same
  shared fixture) recognise, for `anthropic` accounts, `Rate limit […]`,
  `Out of credits`, `Usage limit reached` and `You've hit your [session|usage|weekly ]limit`
  (straight or curly apostrophe), and the channel a structured
  `{provider:"claude", kind:"rate_limit", resets_at?}`. The reset is
  `(resets <ISO>)` or `resets 2am (UTC)` / `resets 11:50pm (UTC)` (the next such
  UTC clock time, strictly after now: the transaction time on the API, an
  explicit `now` in the fixture); unparsable means no `until` and the default
  cooldown. Structured reports carry a fixed reason, never log text.
- **Claims wait for quota.** `POST /tasks/claim` returns nothing (no attempt
  consumed, the task stays `ready`) while at least one account is `exhausted`
  and none is `available`. Fleets with no accounts, or with any available
  account, are unaffected. When `recover()` returns accounts to `available`
  after `exhausted_until`, claims work again. The overview reports this as
  `accounts.awaiting_quota`, with the refill time in `accounts.next_reset_at`.
- **Availability is not access.** An `available` account means the registry
  may lease it. It does not mean a given agent may use it through the
  credential gateway or has the executable for it. The route diagnostic
  ([task models](task-models.spec.md) 3.5) reports both as `unknown` unless an
  attempt reported the failure.
- **Expired login (3.14).** A provider login that expired ([failure
  classes](failure-classes.spec.md) 3.2, `auth_expired`) blocks its account, not
  the task:
  - **Exclusion.** `account.auth_rejected` and `account.auth_expired` are recorded;
    the derived `lease_block` `auth_rejected` keeps the account out of `_ranked`,
    the engine pool, task engine choice and execution routes until it clears. The
    account state does not change (no new state, no migration). Another account of
    the same provider, or the next chain alternative, serves the requeued task.
  - **Notice.** One open `policy` decision per account (subject type `account`,
    audience `human`, options `approve` = mark available, `reject` = dismiss)
    names the account and says its login must be renewed. Repeated failures add
    events, never a second notice. No token or credential text is stored.
  - **Way back.** Any of these clears the block: `POST
    /api/accounts/{id}/mark-available` (admin; dashboard "Mark available"; MCP tool
    `mark_account_available`, admin only; answering the notice `approve`), a
    replaced credential, a successful quota probe, or an accepted run. Each also
    cancels the notice (the recovery loop cancels it for the automatic clears) and
    wakes `awaiting_quota` tasks. "Mark available" also resets an `exhausted`
    account to `available`; a `disabled` one stays disabled.

# 4. Open Questions

Proxy-delivered leases (`credential_delivery: "proxy"`, [credential proxy](credential-proxy.spec.md)
3.1) are selected like any other, but never reuse a held lease: each claim gets
its own, so ending the claim ends exactly that token. Whether they need a
maximum age is open.

Priority is operator-set and static; there is no quota-aware weighting. Whether
a rate-limited-but-not-exhausted account should rank lower is not decided.

# 5. Constraints

Single-node spec applies: no new service, no migration (3.6 derives its Task
fields from accounts, leases and events; the lease row's
`providers` column is kept and now records the runtime capability list). No
network calls inside a write transaction. Credentials are returned only in the
lease response, are written only to the OneCLI vault, and never to logs, events,
the model-policy snapshot or `argus-delegate` output.

# 6. Implementation Consequences

- `packages/core`: `accounts.py` (`role_accepts`, `LeaseRequest.runtime_providers`,
  `ExhaustedReport.runtime_providers`), `fleet.py` (retired options dropped),
  `engines.py` (`best_priority`).
- `apps/api`: `accounts/service/` (`_store.py`, `registry.py`, `selection.py`,
  `leasing.py`, `failover.py`, re-exported by `__init__.py` — `_try_lease`,
  `exhausted`, `earliest_reset`), `engines/router.py` and `routes.py`, `config.py`,
  `fleet/runtimes.py`, `fleet/templates.py`, `mcp_server.py`; OpenAPI and client
  types regenerated.
- Rollout of the Claude sentinel stub needs two layers: the NanoClaw **host**
  (`install.sh` adds `argus-claude-stub.ts` and wraps `onecli.ts`; rebuild and
  restart the host) and the **agent image** (`argus-delegate.mjs`, via
  `engines/install-engines.sh` and any project layer built on it). Running
  containers keep their old mounts and delegate: recreate them.
- `integrations/nanoclaw`: `argus.ts` (global leases, idle rebalance, held
  accounts to the model policy), `argus-accounts.ts` (`runtimeProviders`),
  `engines/` (policy context, delegate identity), `provision.sh`, README. Recreate
  worker instances (and re-run `install.sh`) to pick the change up; no deployment
  is part of this change.
- Quota failover (3.6): `packages/core` `quota.py` (patterns), `tasks.py`
  (`Action.REQUEUE`, `ready → blocked`, `refill_at`, `serving_account`,
  `failover`), `accounts.py` (`AwaitingQuotaRequest/Result`); `apps/api`
  `accounts/service/` (`failover.py`: `fail_task`, `exhausted`, `mark_awaiting_quota`),
  `tasks/service.py` (`pause_for_quota`, `await_quota_ready`, `block_switch_failed`),
  `accounts/eligibility.py`, `tasks/routes.py`,
  `accounts/routes.py`; dashboard `failover.tsx`; OpenAPI and client regenerated.
- Rollout: the channel change (`argus.ts`, `argus-accounts.ts`) needs the NanoClaw
  **host rebuilt and restarted** (it loads the channel) and Argus upgraded first
  (the channel calls `/accounts/awaiting-quota`; an older Argus answers 404, which
  the channel logs and ignores). Provide `agentLogTail` from the host to enable the
  log-derived case.
- Claude quota block in the runner: `integrations/nanoclaw/overlays/claude-rate-limit.ts`
  and `patch-claude-rate-limit.py` (run by `install.sh`). It lives in the agent
  image: rerun `provision.sh` (README, "Updating an installed copy") and recreate
  the worker instances.

## Verification boundary

- Commands:
  - `uv run pytest -q -p no:cacheprovider apps/api/tests/test_accounts.py apps/api/tests/test_account_failover.py apps/api/tests/test_task_account_pins.py packages/core/tests/test_local_accounts.py packages/core/tests/test_quota.py`
  - `make test` runs the whole Python and Node suite.
- Verified: unit and fake-API level only. These tests run the account service, lease
  and quota-failover logic against an in-memory database, an in-memory secret store
  and a fake clock, and the HTTP routes through a test client. They also match the
  quota patterns against recorded notice fixtures.
- Not verified: leasing and failover against real Claude, Codex or other harness
  CLIs and real quota notices; the NanoClaw channel and host changes
  (`integrations/nanoclaw`), the Claude sentinel stub and the runner quota block
  (no test in the commands above covers them); any deployed or production node.
