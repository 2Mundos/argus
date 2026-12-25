---
status: implemented
created: 2026-11-19
updated: 2026-12-25
---

# Google (Antigravity) accounts: import, harness and executor lease, delegated CLI

Builds on [engines](engines.spec.md), the account pool in
[worker lifecycle 3.9](worker-lifecycle.spec.md) and the harness/executor pattern of
[Muse accounts](muse-accounts.spec.md), [Cursor accounts](cursor-accounts.spec.md) and
[Copilot accounts](copilot-accounts.spec.md). Single-node rules apply
([spec](single-node.spec.md)): no new service; reuse the existing `engine` and `executor`
lease roles.

# 1. Purpose and Scope

Make a Google Antigravity credential (either a Gemini API key or an imported
Google OAuth subscription login) a normal Argus **account**, validate its shape
on create and replace, and deliver it to both the NanoClaw **harness** (`agy acp`,
supporting single-layer and paired execution chains) and the **delegated**
Antigravity CLI (`argus-delegate agy`):

- **Import**: the operator stores either `{"api_key": …}` (`kind: "api_key"`)
  or an imported `agy` OAuth login document (`kind: "subscription"`): either the
  native `antigravity-oauth-token` / `antigravity-oauth-token-unified` shape
  `{"token": {"access_token", "refresh_token", "expiry", …}, "auth_method": "consumer"}`
  or the flat shape `{"access_token", "refresh_token", "expiry"}`. Extra CLI
  metadata (`unified`, `id_token_email`, …) is tolerated. Settings files
  (`settings.json`, `config.json`) without a credential are rejected; errors name
  fields and rules only, never values.
- **Sign-in**: instead of importing a file, the operator signs in from the
  dashboard. `POST /api/accounts/google-login` (`{name?, renew_account_id?}`) runs
  `agy login --no-browser` on a pty in a private `0700` temp `HOME`. The
  environment is an allowlist (`HOME`, `XDG_*`, `PATH`, `TERM`, `LANG`,
  `NO_BROWSER`, stub `BROWSER`/`xdg-open`); no host keyring, API key or Argus
  secret is inherited. The client writes `antigravity-oauth-token-unified` or
  the older `antigravity-oauth-token`. `GET` polls, `POST .../code` hands over
  the authorization code or callback URL once, `DELETE` cancels. The link (only
  `https://accounts.google.com`) is shown only while pending and only to the
  starting token; client output is never logged or returned. On success the
  token file is validated and stored as a new `google` account, or replaces the
  credential of `renew_account_id` (settings kept, login block cleared, like a
  credential replacement). Reason codes are fixed (`login_rejected`,
  `token_not_found`, `token_format`, `expired`, `no_token`, `client_exited`,
  `no_url`, `url_not_allowed`, `output_too_large`, `start_timeout`). The same
  login manager pattern as Claude (`login_base.py`). The client is
  `ARGUS_AGY_BIN`, else the pinned download ([login clients](login-clients.spec.md)).
  The Add account **Google** tile offers a Gemini API key or Sign in with
  Google. The Accounts view offers "Sign in again" on every Google
  **subscription** account and opens that dialog by itself, once per account,
  when that account's credential is rejected (the lease block).
- **Lease**: the `engine` lease role may select a `google` account (harness), and
  the `executor` lease role may select one next to the engine's account.
- **Delivery**: the NanoClaw channel (trusted host) writes the credential into
  the OneCLI vault using generic path-scoped secrets. The worker holds only a
  **non-secret sentinel** (native worker: `apps/worker/src/argus_worker/sessions/agy.py`
  writes the sentinel files and uses the native credential proxy's CONNECT mode, see [credential proxy](credential-proxy.spec.md) §3.2; `paired.py` forwards sentinel env for `argus-delegate agy`), and the gateway injects the real credential on the
  wire for the hosts and paths `agy` authenticates against (§3, delivery). The
  real key or OAuth token never enters the container, image, checkout or a log.
- **Selection**: both engine and executor leases pick the best usable account across
  all runtime-supported providers by priority
  ([global account selection](account-selection.spec.md)); a Google account is
  leased when it ranks first or when an execution chain (single-layer or paired)
  or task pin selects `agy`/`google`.

# 2. Non-Goals

- Reading host `~/.gemini/antigravity-cli`, the OS keyring, `gcloud` ADC, live
  Argus secrets or `.env` from agents. Import is something the operator does,
  naming the credential; Argus never looks in those places.
- Refreshing Google OAuth access tokens inside the NanoClaw channel or worker
  container; refresh runs only in the Argus control plane (which owns the SOPS
  store) before leasing and via its periodic background pass when the Credential
  Proxy is enabled, never in workers. The channel still rejects expired or
  near-expired tokens at apply time (five-minute margin, matching Cursor).
- Reading Google/Antigravity quota from an undocumented endpoint: quota stays
  `unknown` with `no_provider_source`, never `0`.
- Running a paid Google/Antigravity model call in CI; fleet acceptance is a
  parent-run bounded smoke with a real leased account.

# 3. Decisions Made

- **Account shape** (`packages/core/src/argus_core/google_auth.py`):
  `provider: "google"`, two mutually exclusive shapes, never mixed:
  - API key (`kind: "api_key"`): `{"api_key": …}`. Rejects empty, whitespace,
    extra keys, or OAuth tokens (`ya29.` / `1//`) pasted as an API key.
  - OAuth subscription (`kind: "subscription"`): either the native
    `antigravity-oauth-token` document (`{"token": {"access_token": …}, …}`) or
    a flat object with `access_token` (and optional `refresh_token`, `expiry`,
    `token_type`, `expires_in`, `auth_method`). Additional CLI metadata fields
    (such as `id_token_email` or `scope`) are tolerated and ignored, never
    echoed. Rejects API keys (`AIza…`) in `access_token`, malformed `expiry`, or
    expired access tokens without a `refresh_token` at import. When
    `refresh_token` is supplied, an expired `access_token` is accepted so the
    control plane can refresh it before leasing; `refresh_token` is stored in
    SOPS and never enters worker containers.
  Kind is derived from the credential on create and credential update. Responses
  and events never echo any token or key.
- **Dashboard onboarding**: the Add account wizard's **Google** tile opens a
  dedicated dialog with two paths: a Gemini API key (`provider: "google"`,
  `kind: "api_key"`, `credential: {"api_key": …}`) or Sign in with Google. It
  never opens the custom-provider form. The **Custom provider** form keeps a
  "Google (OpenAI-compatible)" preset (`provider: "custom"`, label `google`) for
  the OpenAI-compatible endpoint only; such an account is never leased to `agy`.
- **Remediation of Google AI Studio keys saved as `custom`** (before this
  change the tile created `provider: "custom"`, label `google`). Nothing is
  migrated automatically: Argus never reads a stored key back or rewrites a
  credential or unrelated account.
  1. Find them (read-only): `GET /api/accounts`, keep `provider == "custom"` with
     `config.label == "google"` or a `config.base_url` on
     `generativelanguage.googleapis.com`.
  2. For each one the operator wants for Antigravity, add a new account with the
     Google tile (or `POST /api/accounts` with `provider: "google"`), entering
     the Gemini key again or signing in. Check it under Engines (Antigravity
     `accounts.available`).
  3. Keep the old custom account if its OpenAI-compatible use (harness, custom
     executor) is still wanted; otherwise disable and then delete it. Skipping
     this step is safe, since the two accounts are independent.
- **OAuth token refresh** (`apps/api/src/argus_api/accounts/google_refresh.py`):
  Google OAuth access tokens expire after 1 hour (`expires_in: 3600`). Before
  `POST /api/accounts/lease` (for any `engine` or `executor` lease that includes
  `google`) and before `POST /api/tasks/claim` (pre-reservation and again right
  before execution-chain delivery for a `google` harness or executor, since claims
  may long-poll), the control plane inspects usable Google OAuth accounts outside
  any write transaction and refreshes any credential whose `expiry` is within
  10 minutes (or already past) and that carries a `refresh_token`, serialized per
  account. When the Credential Proxy is enabled (`ARGUS_CREDENTIAL_PROXY_BIND`
  is set) and `ARGUS_GOOGLE_REFRESH_INTERVAL_S` is above `0` (default `60` s; `0`
  turns it off), a supervised background loop (`google_refresh` in
  `apps/api/src/argus_api/main.py`, not registered in readiness `loops`) runs
  the same pass (`GoogleTokenRefresher.refresh_pass`) periodically on the shared
  `app.state.google_refresher`, sharing the account set, per-account locks,
  `ATTEMPT_COOLDOWN`, outcomes, and events (`account.credential_rotated`,
  `account.auth_rejected`) with the claim and lease paths so proxied tokens stay
  fresh between claims:
  - **Direct HTTP**: when `client_id` and `client_secret` are provided in the
    credential document or via `ARGUS_GOOGLE_OAUTH_CLIENT_ID` /
    `ARGUS_GOOGLE_OAUTH_CLIENT_SECRET`, posts `grant_type=refresh_token` to
    `https://oauth2.googleapis.com/token`. The client must be the one that issued
    the refresh token: `agy login` credentials (`"unified": true`) and older ones
    come from different clients. No upstream OAuth client secret is committed in
    Argus.
  - **CLI-delegated fallback**: otherwise, resolves `agy` in order from
    `ARGUS_AGY_BIN`, `PATH`, `~/.local/bin/agy`, or the pinned `agy 1.6.1`
    client downloaded on first use into `<data_dir>/tools/agy-1.6.1/agy` via
    `accounts/clients.py` (SHA-512 verified, matching `install-agy.sh`;
    disabled when `ARGUS_CLIENT_DOWNLOADS=0`, so containerized API deploys
    refresh automatically without bundling `agy` in the API image). Stages the
    credential with a past `expiry` in an isolated `0700` temp `HOME`
    (scrubbing D-Bus, keyring, `XDG_RUNTIME_DIR` and API-key env vars, with
    `NO_BROWSER=1`), runs
    `agy --output-format stream-json --model __argus_refresh_probe__ -p .` so
    `agy` refreshes the token and exits before any model call, validates the
    updated file, and removes the temp directory.
    - **File name.** `agy` picks the OAuth client by token file, and Google rejects
      a refresh token presented by a client that did not issue it. A credential
      with `"unified": true` (every `agy login`, so every dashboard sign-in) is
      staged as `antigravity-oauth-token-unified` next to the empty
      `antigravity-oauth-token-unified-session` marker `agy` requires; any other
      as `antigravity-oauth-token`.
    - **Failure.** After any failed refresh `agy` prints "Authentication required"
      and waits 60 s for a sign-in. Argus kills it at that prompt (or after 20 s)
      and searches its output and its `cli.log`, the only place `agy` writes the
      reason, for a permanent error code. Neither is ever logged or returned: they
      hold a sign-in link. Any other reason is transient.
  - Refreshed credentials preserve original shape (native or flat), extra
    metadata fields, and any rotated `refresh_token`, and are written back to
    SOPS. Permanent rejection (`invalid_grant` / `unauthorized_client`) records
    `account.auth_rejected` with a fixed non-secret reason so the account is not
    repeatedly leased; transient errors leave it eligible for retry.
- **Mid-lease credential refresh**: claim/lease delivery is a snapshot, so a task
  that outlives the delivered token (refreshed only when within 10 minutes of
  expiry) would present an expired token on later invocations, and an
  execution-chain lease cannot be re-leased (`execution_lease_owned`).
  `POST /api/accounts/{account_id}/credential/refresh`
  (`{task_id, attempt, role, force}`) returns the lease with a current credential.
  It requires the live claim and the caller's live lease on the account (released,
  superseded or stale attempt: `409`, e.g. `not_leased`), refreshes through the
  same path as above, and fails closed, never returning the stale credential:
  `409 credential_refresh_rejected` (permanent; records `account.auth_rejected`,
  renew the account) or `503 credential_refresh_unavailable` (transient). Provider
  traffic is bounded to one attempt per account per 60 s (`ATTEMPT_COOLDOWN`): a
  failure or a forced refresh inside the window is answered from the last outcome.
  A failed attempt also stands for the window against a non-forced call on a
  token that still looks fresh. The token whose refresh failed stays invalid
  (remembered in process memory, independent of the cooldown) until a refresh
  or a credential replacement changes it: after the window the provider is
  retried once, never answered with the rejected token. The token is marked
  before the provider is awaited, so a plain call that overlaps an in-flight
  refresh waits for its outcome instead of answering from the token being
  refreshed. A forced call inside the
  window after a successful refresh (a 401 on the new token) marks that token
  rejected without contacting the provider; a plain call then answers
  `503 credential_refresh_unavailable` until the window ends or the token is replaced. An access-only credential (no
  `refresh_token`) past its expiry is `409 credential_refresh_rejected`.
  A plain call inside the window never returns a token whose stored expiry has
  passed (e.g. a short `expires_in`): it answers `503 credential_refresh_unavailable`
  until the window ends, then refreshes normally.
  `force` refreshes a token whose expiry is not near, for a provider 401 on it.
  Tested deterministically with fake tokens and an injected token endpoint
  (`apps/api/tests/test_google_accounts.py`). The historical 401 of task 62c4b502
  is not proven to be this mechanism.
  - **NanoClaw caller.** The lease apply writes the token into the three vault
    secrets (`argus-<identifier>-google-userinfo`, `-google-cloudcode-daily`,
    `-google-cloudcode`) once. While a task holds the lease, `GoogleCredentialRefresher`
    (`argus-accounts.ts`) keeps one timer per role (engine, executor): 8 minutes
    before the delivered token expires it calls the refresh endpoint, then updates
    the same three secrets in place (`refreshGoogleSecrets`; no assignment changes)
    and arms the next cycle from the new expiry (40 minutes when the credential
    states none). `503 credential_refresh_unavailable` and a failed vault write
    are retried every 65 s, at most four times and only before the old expiry.
    Any other `409` (`not_leased`, a stale attempt), a missing claim, the end
    of the attempt, a lease release or an engine switch stops the timer; a refresh
    that finishes after the stop writes nothing. `409 credential_refresh_rejected`
    is permanent: no retry, and the attempt fails once (an execution-chain task
    advances with `auth_expired`, any other task is failed as `provider_failure`
    with the account named); the server already recorded `account.auth_rejected`,
    so the channel reports nothing more.
  - **A 401 that still happens.** agy prints its 401 as an assistant message
    (`⚠ UNAUTHENTICATED ... Expected OAuth 2 access token`); the overlay turns
    that exact shape into the error `agy_auth_expired` and the runner sends the
    failure notice with `providerFailure {provider: "agy", kind: "auth_expired"}`.
    Once per attempt the channel forces a refresh (`force: true`), re-applies and
    sends the turn again. A second 401, a `503` or a lost lease fails the attempt
    with a fixed reason ("Antigravity (agy) rejected the Google credential and the
    refreshed one") and a class that is not an exhaustion, so the account stays
    available to other tasks: `POST /tasks/{id}/fail` with `provider_failure`, or,
    on an execution route, an `advance` with reason `provider_protocol` (never
    `auth_expired`, which blocks the account for everyone), so requeue or failover
    runs. A 401 alone is never `auth_rejected`: the vault copy may only be stale.
  - No token, refresh token or authorization value is logged or reported; the
    logs carry the role, the account name, the HTTP status and the error code.
  - The native worker path needs none of this: the credential proxy resolves the
    token per request ([credential proxy](credential-proxy.spec.md)).
  - Open questions: the orchestrator (chat) lease has no task claim, so the
    endpoint refuses it and no timer runs for it; a turn there that outlives its
    token fails with the provider's own text until the next lease. Fixing it needs
    a server change (a refresh scoped to the orchestrator lease). No existing
    failure kind means "fail over or requeue without blocking the account": the
    non-chain `provider_failure` carries it today. Not covered offline: a live
    Google refresh and a live agy 401, which need separately authorized live
    verification.
- **Harness and executor provider**: `google` joins `anthropic`, `openai` and `muse`
  in `ENGINE_PROVIDERS` (never in `EXECUTOR_ONLY`); both the `engine` and `executor`
  lease roles may return it. The `agy` harness and executor both run on the `google`
  provider ([task models](task-models.spec.md) 3.1,
  [execution chains](execution-chains.spec.md) 3.2).
- **Harness runtime** (`integrations/nanoclaw/overlays/agy-provider.ts`,
  `integrations/nanoclaw/overlays/agy-host.ts`):
  - The runner drives `agy acp --dangerously-skip-permissions --disable-telemetry --gemini-dir <dataDir>`
    over stdio JSON-RPC (ACP v1) with an explicit model (never the CLI's default).
  - A per-group writable host mount (`v2-sessions/<group>/.agy-shared` →
    `/home/node/.agy-data`) persists Antigravity session databases across container
    respawns while leaving `HOME` (`/home/node`) untouched for git, ssh and other tools.
  - Before spawning `agy acp`, the provider stages auth inside `<dataDir>/antigravity-cli/`
    from the gateway-supplied sentinel and fails closed if neither mode is present:
    API key mode (`GEMINI_API_KEY === AGY_SENTINEL_API_KEY`) writes `settings.json`
    (`{"modelProvider":"gemini"}`) and removes any stale `antigravity-oauth-token`;
    OAuth mode copies the read-only sentinel stub (`ARGUS_AGY_OAUTH_STUB` or
    `/home/node/.gemini/antigravity-cli/antigravity-oauth-token`) into
    `<dataDir>/antigravity-cli/antigravity-oauth-token` (`0600`), clears
    `modelProvider` in `settings.json`, and scrubs `GEMINI_API_KEY` from the child env.
  - Model and reasoning effort are applied on the opened session via ACP
    `session/set_config_option` (`configId: "model"`, then `configId: "thought_level"`
    when `effort` is set). Stored continuations resume via `session/load`; an unknown
    session (`-32002`) falls back to `session/new`. Runner instructions and startup
    memory are appended via `_meta.antigravity.systemPrompt.append` on new sessions.
  - Default model in `model-policy.defaults.json`: `gemini-4-neon` for `harness` and
    `implementation`, so a worker switching to `agy` never keeps a previous engine's
    model.
- **Delivery** (`integrations/nanoclaw/argus-accounts.ts`,
  `integrations/nanoclaw/argus-agy-stub.ts`): generic OneCLI secrets per agent
  group, distinct per auth mode, with no broad host wildcards:
  - **API key mode**: `argus-<group>-google-gemini` on host
    `generativelanguage.googleapis.com`, path `/v1beta/models*`, injecting
    header `x-goog-api-key: {value}`. The trusted host gives the worker the
    non-secret sentinel `GEMINI_API_KEY` and strips any OAuth stub.
  - **OAuth subscription mode**: three generic secrets with header
    `Authorization: Bearer {value}`:
    - `argus-<group>-google-userinfo` on `www.googleapis.com`, path
      `/oauth2/v2/userinfo`
    - `argus-<group>-google-cloudcode-daily` on
      `daily-cloudcode-pa.googleapis.com`, path `/v1internal*`
    - `argus-<group>-google-cloudcode` on `cloudcode-pa.googleapis.com`, path
      `/v1internal*`
    The trusted host mounts a read-only sentinel stub at
    `/home/node/.gemini/antigravity-cli/antigravity-oauth-token` (fake
    `access_token`, fake `refresh_token`, far-future `expiry` `2099-01-01T00:00:00Z`
    so the CLI never attempts a refresh inside the container) and strips
    `GEMINI_API_KEY`.
  - In selective mode `reconcileSecretAssignments` keeps only the secrets of
    currently held leases, so switching between API-key and OAuth `google`
    accounts unassigns the previous mode's secrets cleanly.
- **Child runtime** (`argus-delegate agy`):
  - `authStatus` accepts only the gateway sentinel `GEMINI_API_KEY` (API key
    mode) or a present `antigravity-oauth-token` stub (OAuth mode). Missing
    both exits `78` with `{"blocked":"auth_missing"}`.
  - `prepareAgyEnv` creates a per-run private `HOME` (`0700`) under
    `{authorized cwd}/.argus-delegate-runtime/agy-home/<uuid>/`, removed when
    the delegate exits, with `NO_BROWSER=1`. In OAuth mode it copies the
    read-only sentinel stub into the private `HOME` (`0600`) and scrubs
    `GEMINI_API_KEY`; in API key mode it keeps only the sentinel
    `GEMINI_API_KEY` and writes no OAuth file.
  - **Invocation**:
    - API key mode adds `--settings '{"modelProvider":"gemini"}'`.
    - Always passes `--output-format stream-json` and `-p <prompt>` (prompt via
      argv).
    - Read-only delegation passes `--mode plan` (and omits
      `--disable-slash-commands`, because `agy 1.5.12` warns that `--mode plan`
      has no effect when slash command expansion is disabled).
    - Write mode passes `--dangerously-skip-permissions` and
      `--disable-slash-commands`.
    - Explicit `--model <id>` and `--effort <low|medium|high|xhigh|max>` are
      forwarded when set.
  - **Auth probe** (`argus-delegate agy --auth-probe`): runs credential-presence
    and `agy --version` checks, then makes one read-only metadata request
    through the gateway: `GET https://generativelanguage.googleapis.com/v1beta/models`
    (`x-goog-api-key`) in API key mode, or
    `GET https://www.googleapis.com/oauth2/v2/userinfo` (`Authorization: Bearer`)
    in OAuth mode.
- **Usage & live log**:
  - `parseUsage("agy", stdout)` reads the final `{"event":"result"}` event's
    `result.usage` (`input_tokens`, `output_tokens`, `cache_read_tokens`),
    verified against `agy 1.5.12` (where `input_tokens` already excludes
    `cache_read_tokens` and `output_tokens` already includes `thinking_tokens`),
    plus `init.model` and `result.num_turns`. Failed zero-token runs report
    `not_reported`.
  - `livelog.mjs` streams `init`, `step_update` (`agent_response` `text_delta`
    and tool calls), and `result` events; the native worker's
    `sessions/livelog.py` (`agy_event_lines`) formats the same events for Agy
    harness turns.
  - Native worker (`sessions/agy.py`) captures `conversation_id` from `result`
    (falling back to `init`) and resumes subsequent in-attempt turns with
    `--conversation <id>` (kept over `--resume` / `-r` for compatibility with
    `agy 1.5.12` as well as the pinned `1.6.1` image; unknown IDs fail loudly
    starting in `agy 1.5.20`). `observed_harness_model`
    reads `init.model` for `agy` harness executions.
  - **Harness read-only decision (`agy 1.6.1`).** `sessions/agy.py` keeps
    `--dangerously-skip-permissions --disable-slash-commands` regardless of
    `repo_writable` (matching `claude.py` and `cursor.py`; only `codex.py`
    enforces read-only via `bwrap`). Offline probing against a mock Gemini SSE
    server showed `--mode plan` alone prevents `run_command` from running even
    for benign read-only commands (breaking `argus-task` and `git diff` in
    harness review/response tasks), while
    `--mode plan --dangerously-skip-permissions` lets `run_command` write files.
    Read-only `--mode plan` stays scoped to `argus-delegate agy --read-only`.
- **Failure classes**:
  - `agyAuthRejected` detects `UNAUTHENTICATED` / HTTP 401 and 403 in
    `AGY_ERROR` stderr JSON or `result.error` (`Eligibility check failed:
    UNAUTHENTICATED (code 401)` / `Error 401, Message: API key not valid`) and
    queues `account.auth_rejected` to the host with a fixed reason.
  - `QUOTA_NOTICES` (`packages/core/src/argus_core/quota.py` and
    `integrations/nanoclaw/argus-accounts.ts`) classifies Google `HTTP 402` /
    `HTTP 429` / `RESOURCE_EXHAUSTED` (including `"prepayment credits are
    depleted"` and `"exhausted your capacity"`) as `quota_exhausted`.
  - **Agy quota notice.** A spent plan ends the turn normally: agy's assistant
    message is `Individual quota reached. Please upgrade your subscription to
    increase your limits. Resets in 74h28m41s.` (in the Agy transcript the runner
    later quotes it in `<undelivered_text>`). The overlay recognises the whole short
    single-line message (a model that merely mentions quotas never matches), also
    when it was followed by an empty final message, and fails the turn with
    `agy_quota_exhausted: <notice, 200 characters>`; the runner sends
    `providerFailure {provider: "agy", kind: "rate_limit", notice}`, which exhausts
    the held `google` account (`quota_exhausted`, source `structured`) and advances
    the route through the usual quota path. A notice line in the agent log tail is
    the fallback (`classifyLogTail`); the host also reads it on every heartbeat of a claim
    that holds a `google` account, so a turn that ended with no failure notice (the
    reply only reached the log) still exhausts the account and moves the attempt on. The native worker's `agy.py` reads the same
    notice as the final `response`, as `result.error`, or as an empty response after
    an `agent_response` step carried it. A 401 is never an exhaustion.
  - **Relative reset.** `Resets in 74h28m41s` (any of `d`, `h`, `m`, `s`, each
    once) is read as now plus the duration: `until` with reset status `stated`. A
    zero or over 30-day duration, or any other wording, stays `ambiguous` with the
    provider's words (never a guessed time); no wording is `absent`.
  - The delegated `agy` executor (`argus-delegate.mjs`) classifies no provider
    quota today; a quota notice there is an ordinary executor result (open item).
- **Quota** ([account usage](account-usage.spec.md) 3.3): no documented
  per-account quota endpoint is polled; a `google` account reads `unknown` with
  reason `no_provider_source`, never `0`.
- **Engine catalogue** (public API): Antigravity (`id: "antigravity"`,
  `harness: "nanoclaw provider agy"`, `executor: "agy"`, `account_provider: "google"`)
  has both layers (`harness` and `executor`, deprecated `role: code_executor`),
  default-on in the agent image via `install-agy.sh` (pinned `1.6.1` tarball,
  SHA-512 verified for both `x64` and `arm64`).

# 4. Open Questions

- Whether enterprise Google Cloud / Vertex endpoints
  (`businessaicode.googleapis.com`, regional Vertex hosts) should be added
  alongside consumer Cloud Code and Gemini API endpoints.

# 5. Constraints

- Admin scope for import and credential replace. Workers lease only; the
  container never sees a real API key, OAuth access token or refresh token.
- Lease apply runs on the NanoClaw host, not in the worker container.
- No credential value in a response, listing, event, log, error, or delegate
  report.
- No network call inside a write transaction.

# 6. Implementation Consequences

- `packages/core`: `google_auth.py`; `accounts.py` (`EXECUTOR_ONLY`);
  `tasks.py` (`EXECUTOR_PROVIDERS`, `ExecutorModel`); `difficulty.py`;
  `model_trace.py`; `quota.py`; `execution_chains.py` (`agy`/`google` selector
  and effort levels).
- `apps/api`: `google` validation on create/replace; `accounts/google_login.py`
  dedicated `agy login`; `accounts/google_refresh.py` pre-lease and periodic
  Credential Proxy OAuth refresh (`refresh_pass`, `run`); `config.py`
  (`ARGUS_GOOGLE_REFRESH_INTERVAL_S`, `ARGUS_AGY_BIN`); `main.py`
  (`google_login` manager and `google_refresh` supervised loop);
  auth-rejection reason in `accounts/service.py`; `antigravity` entry in
  `engines/catalog.py` and `engines/image_tools.py`; regenerated OpenAPI
  client (`make openapi`).
- `integrations/nanoclaw`: `argus-accounts.ts` (API key + OAuth mappings, `engine: "agy"`),
  `argus-agy-stub.ts` (sentinel env / OAuth stub mount), `install.sh` (`onecli.ts`
  hook and `CODEX_ENV_ALLOWLIST`), `argus.ts` (`PIN_PROVIDERS`, `renderTask`),
  `overlays/agy-provider.ts`, `overlays/agy-provider.test.ts`, `overlays/agy-host.ts`,
  `patch-claude-rate-limit.py` (the `auth_expired` failure notice of an agy 401),
  `GoogleCredentialRefresher` and `refreshGoogleSecrets` in `argus-accounts.ts`,
  (ACP harness provider and per-group state mount), `provision.sh`,
  `engines/install-agy.sh` (SHA-512 pinned `1.6.1` installer),
  `engines/patch-engines-dockerfile.py`, `engines/install-engines.sh`,
  `engines/smoke.sh`, `engines/argus-delegate.mjs`, `engines/livelog.mjs`,
  `engines/usage.mjs`, `engines/model-policy.mjs`, `engines/model-policy.defaults.json`,
  `transcripts-derive.ts`, and recorded stream fixture `engines/fixtures/agy-stream.jsonl`.
- Dashboard: `accountProviders.ts` (`GOOGLE_PROVIDER`, `googleCredentialNotice`),
  `providerIcons.tsx` (`google` mark, `agy`/`antigravity`/`google`/`gemini`
  mapping), `AccountDialogs.tsx` (add and replace dialogs), `AccountPin.tsx`,
  `GoogleAccount.tsx`, `GoogleSignIn.tsx`.
- **Acceptance (automated)**: `make check`; channel/stub/delegate/parser/installer
  unit tests with fake credentials, the recorded `agy 1.5.12` stream fixture,
  and the `agy 1.6.1` transcript recordings (`transcripts/agy/{success-stream,failure-auth}`;
  no live Google call in CI).
- **Acceptance (fleet)**: parent-run `argus-delegate agy --read-only` with an
  explicit model, native CLI exit code `0`, and a controlled nonce echoed in the
  CLI JSON result.

## Verification boundary

- Commands:
  - `uv run pytest -q -p no:cacheprovider packages/core/tests/test_google_auth.py apps/api/tests/test_google_accounts.py apps/api/tests/test_google_login.py apps/api/tests/test_google_refresh_loop.py`
  - `node --test packages/worker-tools/engines/argus-delegate.test.mjs packages/worker-tools/engines/usage.test.mjs packages/worker-tools/engines/livelog.test.mjs`
  - `pnpm --filter @argus/dashboard exec vitest run src/views/AccountsGoogle.test.tsx src/views/Accounts.test.tsx src/views/GoogleSignIn.test.tsx`
  - `make check`
- Verified: unit, fake-API, fake-ACP, and offline real-binary proxy/ACP probe level
  against `agy 1.5.12` (verified `x-goog-api-key` on `generativelanguage.googleapis.com`,
  sentinel `antigravity-oauth-token` on `www.googleapis.com` and
  `daily-cloudcode-pa.googleapis.com`, `stream-json` usage/error output, and
  `agy acp --gemini-dir` `initialize`, `session/new`, `session/load` (`-32002` miss),
  and `session/set_config_option` for `model` and `thought_level`).
- Verified (fake clock, fake vault and fake API): the refresh `PATCH`es the three
  secrets before the old expiry once per cycle and stops on release; a 401 turn
  gets one forced refresh and one retry, a second 401 fails the attempt with no
  `auth_rejected` report; `409 credential_refresh_rejected` does not retry;
  `503` retries are bounded; `not_leased` stops the timer; no fake token appears
  in logs, progress or failures (`argus-accounts.test.ts`,
  `overlays/agy-provider.test.ts`).
- Not verified: a live paid Gemini API or Google OAuth subscription call or live
  `agy acp` harness turn; an agent Docker image build running `install-agy.sh` and
  `smoke.sh`; a real OneCLI gateway swap in a live worker container; any production node.
