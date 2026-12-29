---
status: implemented
created: 2026-10-16
updated: 2026-12-29
---

# Codex accounts: import, dedicated login, engine selection

Builds on [engines](engines.spec.md) and the account pool in
[worker lifecycle 3.9](worker-lifecycle.spec.md). Single-node rules apply
([spec](single-node.spec.md)): no new service; one small migration (lease roles).

# 1. Purpose and Scope

Make a ChatGPT login (a Codex `auth.json`) a normal Argus **account**, by two
equal paths that end in the same record, and let the pool choose the engine:

- **Import**: the operator gives an `auth.json` they are already authorised to
  use (for example the Codex Desktop file). The dashboard sends the document;
  Argus validates its shape and stores it encrypted (SOPS) as an account.
- **Dedicated login**: Argus drives the official Codex client's device-code
  login for this account only and stores the resulting `auth.json` the same way.
- **Lease and apply**: a worker leases the account like any other. The session container
  gets a sentinel `auth.json`, and the [credential proxy](credential-proxy.spec.md) swaps
  the real token in on the wire. The worker runs the harness (`codex`/`claude`) that matches
  the leased account.
- **Fallback between engines**, explicit and evented.

# 2. Non-Goals

- Reading `~/.codex`, Hermes or any host login by itself. Import is something
  the operator does, naming the document; Argus never looks in those places.
- Mounting host login directories into workers.
- Inventing an API key for a ChatGPT login, or measuring balance by a paid probe.
- A balance model. Quota is what providers report (`exhausted`, or the window
  percentages a free read-only probe returns, see
  [account usage](account-usage.spec.md)), otherwise unknown, and unknown is
  never treated as zero.
- A second credential store. SOPS is the store; the credential proxy is the delivery path.

# 3. Decisions Made

- **Account shape.** `provider: "openai"`, `kind: "subscription"`, credential =
  the `auth.json` document as is (`auth_mode`, `tokens.{id_token,access_token,
  refresh_token,account_id}`, `last_refresh`). `auth_mode: "apikey"` documents
  (`OPENAI_API_KEY`) are accepted as `kind: "api_key"`. Argus validates the
  shape on create and update; errors name the missing field, never a value.
  Responses and events never contain the document.
- **Import and login produce identical records.** Neither path is a condition
  of the other: a Desktop-authorised import activates Codex without any login.
- **Dedicated login** is a session object held in memory (not a table):
  `POST /api/accounts/codex-login` starts it (admin), `GET …/{id}` reads
  status, `DELETE …/{id}` cancels, completion creates the account. Rules:
  - runs the pinned official client's `app-server` over stdio; the pin is
    `ARGUS_CODEX_LOGIN_IMAGE` (the agent image), `ARGUS_CODEX_BIN`, or the client
    downloaded on first use ([login clients](login-clients.spec.md)); Argus
    sends `initialize`, then `account/login/start {type: "chatgptDeviceCode"}`
    and waits for the `account/login/completed` notification;
  - a private temporary `CODEX_HOME` (mode 0700, file credential store), deleted
    on completion, cancel, expiry or failure; the client never sees another
    account's files;
  - the response carries `login_id`, `verification_url`, `user_code`,
    `expires_at`. The URL must be `https` on an allow-listed OpenAI host
    (`auth.openai.com`, `chatgpt.com`, `openai.com`); anything else aborts the
    session. The code is a one-time value shown only to the starting admin, not
    logged and not placed in events;
  - at most 2 sessions at a time, 15 minutes each; one session per starting
    token; the process is killed with its group on cancel or expiry;
  - the child's stdout/stderr are never logged; only a fixed status vocabulary
    (`pending`, `completed`, `failed`, `cancelled`, `expired`) and an error
    class are kept.
- **Two leases per agent: engine and executor.** A Codex worker delegates code
  to Claude Code, so it needs two accounts at once. Leases carry a `role`
  (migration `0013`): one active lease per agent and role. The `engine` lease is
  the providers-in-preference lease above; when it lands on `openai`, the
  worker also takes an `executor` lease on `anthropic` (best effort: without
  one, `argus-delegate claude` exits `78 auth_missing`, and Codex still works).
  Exhaustion is reported per role and falls back inside that role first. Each
  held account is usage-accounted separately.
- **Delivery.** The claim delivers only a proxy route and an opaque lease token
  ([credential proxy](credential-proxy.spec.md)). For an API key the worker sets the
  opaque token as `OPENAI_API_KEY` and the proxy's base URL as `openai_base_url` in
  `~/.codex/config.toml`. For a ChatGPT login it writes a sentinel `auth.json` whose
  workspace id (`chatgpt_workspace_id`, the one non-secret field of the lease) is mirrored
  into the `id_token` claim, so Codex's routing discovery matches the workspace the proxy
  token resolves to; the CONNECT proxy swaps the token on the wire. A lease without that
  id is refused. No real token is written to the container, the image, the checkout or a
  log, and a released lease's token stops working.
- **Engine selection.** The leased account's provider decides the harness (`openai`→`codex`,
  `anthropic`→`claude`), fixed for the attempt ([session
  continuity](session-continuity.spec.md) 3.5, 3.6). Each switch is reported to Argus (`engine.selected` event
  with account id, never credentials).
- **Auth expiry.** The worker reads an expired login from the CLI's own error output, only
  for the account it holds, and reports the account with a fixed reason, never the raw
  text. A Codex auth rejection writes `account.auth_rejected` in addition to the
  exhaustion. Free text beyond the recognised quota and auth notices never exhausts an
  account ([failure classes](failure-classes.spec.md)).
- **Lease order is global priority.** Superseding the earlier Codex-first
  provider order: the pool ranks every usable account across providers by
  priority ([global account selection](account-selection.spec.md)), and an
  exhaustion fallback does the same. The engine follows the leased account's
  provider. A fixed executor (`argus-delegate EXECUTOR`) never changes engine
  silently; the switch happens at the lease, is explicit, and is an event.
- **Catalogue authenticated fact comes from the registry.** For engines with an
  `account_provider`, `authenticated` is `true` when an account exists that is
  not disabled (exhausted ones count: the credential exists); with none, the
  ledger's fact stands (a native login inside a worker) and an unknown becomes
  `false`. The entry carries counts of available, exhausted and disabled
  accounts. `usable` additionally needs one **available** account: only a
  reported `exhausted` or a disabled account removes it; quota that is unknown
  stays available.
- **Routing follows account priority.** The engine router picks the usable
  harness engine (`codex` or `claude`) whose best available account has the
  highest priority (ties: engine id); Codex is no longer primary. A code task
  carries `executor` only when the best executor differs from the engine; an
  unusable one never blocks it. `fallback_from` and the reason name an engine
  that was passed over for lack of an available account (none registered, or
  all exhausted or disabled), and the `engine.routed` event carries it too. Any
  other gap (not installed, not validated, an unknown quota) makes that engine
  unusable; with no usable engine the decision is `blocked`.
- **Selection is reported.** The worker reports each engine switch with
  `POST /api/engines/selected` (agent token): `engine.selected` with the
  engine, provider and account id.

# 4. Open Questions

- Argus does not refresh a stored ChatGPT login: an expired one needs a re-import or a new
  login. Using the same login on the Desktop at the same time can also invalidate it (a
  refresh token rotates); prefer the dedicated login for accounts that must run unattended.
- Per-engine budgets across providers.

# 5. Constraints

- Admin scope for import and login. Workers only lease.
- The `auth.json` is never returned by any list/read endpoint; a lease returns
  it only to the agent holding it (existing rule).
- No network call inside a write transaction; the login process runs outside
  `Database.write()` and only the final account insert is a write.
- Login sessions and their temporary homes do not survive an API restart.

# 6. Implementation Consequences

- `packages/core`: `codex_auth.py` (shape validation and a redacted summary).
- `apps/api`: migration `0013_lease_roles.sql`; leases, release and exhaustion
  take a `role`; account create validates `openai` credentials;
  `accounts/codex_login.py` and routes under `/api/accounts/codex-login`;
  catalogue `authenticated` from the registry; router fallback with a reason;
  settings `ARGUS_CODEX_LOGIN_IMAGE`, `ARGUS_CODEX_BIN`; MCP `route_task` and
  the REST route share the same policy function.
- `apps/worker`: `sessions/codex.py` and `sessions/wiring.py` (sentinel files, proxy base
  URL, `bwrap` profiles, hook trust).
- Dashboard: the Accounts view gets the Codex wizard: import a file, or
  generate a login (code and link on the page), with the resulting account
  shown by id and name only.

## Verification boundary

- Commands:
  - `uv run pytest -q -p no:cacheprovider apps/api/tests/test_codex_accounts.py apps/api/tests/test_codex_failover.py packages/core/tests/test_codex_auth.py`
  - `pnpm --filter @argus/dashboard exec vitest run src/codexAuth.test.ts src/views/CodexAccount.test.tsx`
  - `make test` runs the whole Python and Node suite.
- Verified: unit and fake-API level only. Import validation, the device-code login
  flow, engine selection and failover run against an in-memory database, a fake
  secret store and a fake login app-server script rather than the real Codex client.
- Not verified: a real ChatGPT device-code login; the sentinel `auth.json` and the token
  swap with the real Codex CLI in a real worker; the dashboard in a real browser; any
  production node.
