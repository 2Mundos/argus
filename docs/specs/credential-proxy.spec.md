---
status: implemented
created: 2026-12-08
updated: 2026-12-29
---

# Credential proxy (replacing OneCLI)

# 1. Purpose and Scope

Argus previously isolated provider and forge credentials from worker containers
through OneCLI 1.42.0 (`ghcr.io/onecli/onecli:1.42.0`) backed by PostgreSQL 18
(`postgres:18-alpine`), plus an opt-in cleanup loop
([OneCLI cleanup](onecli-cleanup.spec.md), now `superseded`) and seven
provider-specific sentinel stub adapters. OneCLI was pinned to 1.42.0 because
1.43+ dropped the secret-assignment API Argus relied on, and its PostgreSQL
sidecar was the only external database in a standard single-node Argus install
([single node](single-node.spec.md)).

This spec defines the **Argus-owned, lease-scoped Credential Proxy** with no credential store of its own
(`apps/api/src/argus_api/proxy/`), replacing OneCLI 1.42 and PostgreSQL
completely for the [native worker](native-worker.spec.md):

- **Per-lease opaque proxy tokens** derived by Argus when an engine, executor, or
  repository lease is issued, valid only while that lease is active, and
  stable across Argus restarts.
- **Two injection modes** behind one lease table:
  1. **Direct HTTP reverse proxy** for CLIs that honour an explicit base URL
     (`ANTHROPIC_BASE_URL`, `OPENAI_BASE_URL`, OpenAI-compatible `base_url`),
     requiring zero TLS interception.
  2. **Scoped HTTPS CONNECT proxy (per-install ephemeral CA)** for CLIs and Git
     clients that talk HTTPS directly to fixed upstream origins using a
     non-secret sentinel credential (`cursor`, `agy`, `muse`, `github`, `gitea`,
     Claude subscriptions, and subscription CLIs where base-URL override is
     unavailable).
- **Strict host, path, and repository scoping** enforced on the wire for every
  request.
- **Zero external database, zero vault state, zero stale agent cleanup.**

# 2. Non-Goals

- **No general-purpose secret vault or multi-tenant gateway UI.** The proxy
  serves only active Argus leases backed by Argus's existing `SecretStore`.
- **No external services.** No PostgreSQL, Redis, or separate OneCLI container.
  The proxy runs as an optional in-process listener inside `apps/api` (off by
  default unless enabled for local workers).
- **No automatic OAuth refresh inside the proxy hot path.** OAuth refresh stays
  in Argus's existing control-plane refresh paths (`accounts/google_refresh.py`)
  before leasing and in its periodic background pass between claims; the proxy
  reads the current decrypted lease material and fails closed if expired.
- **No wildcard secret injection.** A proxy token never injects a credential on
  an arbitrary host or path; every route enforces an explicit host + path (or
  exact `owner/repository` for Git) allowlist.
- **No Copilot support.** `copilot` is deferred per
  [native worker](native-worker.spec.md).

# 3. Decisions Made

## 3.1 Lease-Scoped Opaque Tokens and Instant Revocation

When `accounts/service` grants an `engine`, `executor`, or `repository` lease
to a `RuntimeKind.WORKER` agent:

- The proxy token is `argus-lease-<lease_id>.<mac>`, where `<mac>` is
  HMAC-SHA256 over `lease_id` under a 256-bit per-install key at
  `$ARGUS_DATA_DIR/proxy-ca/token.key` (mode `0600`). The token itself is
  never stored or logged; Argus recomputes it to verify a request.
- A valid token alone grants nothing: every request also needs the
  `account_leases` row for `lease_id` to be active. The proxy resolves from that
  row and keeps in a short in-memory cache:
  - `(agent_id, task_id, lease_id, account_id, role)`
  - Upstream credential material read from `SecretStore` (API key, bearer
    token, or exchanged short-lived Cursor access token — never refresh tokens)
  - Exact allowed upstream origin(s), path prefix allowlist, and (for
    `repository` leases) exact `owner/repository` path scope.
- The worker supervisor receives only the **opaque proxy token** (or sentinel +
  proxy credentials), never the raw provider or forge secret.
- On `accounts.release`, `accounts.exhausted`, `accounts.auth_rejected`,
  `delete_account`, task completion, cancellation or any other end of the task's
  claim, or lease expiry, the lease leaves the active set and its cache entry is
  evicted through the event bus; subsequent requests with that token fail closed
  with `401 proxy_lease_inactive`. The events are recorded in the same
  transaction as the change that ends the lease; the proxy never makes a network
  call in a write transaction. Built (2b): a lease row carries a `proxy` flag
  (opt-in, `credential_delivery: "proxy"` on the lease request), and ending such
  a lease records `account.lease_released` with `lease_id`. Leases with the flag
  are one per claim and are never reused. No lease TTL exists yet, so expiry is
  the 30 second cache bound plus the end paths above.
- **Restarts.** Because the token is derived, not stored, it stays valid across
  an Argus restart, so a task container whose `HTTPS_PROXY` or base URL embeds
  it keeps working without being recreated. Streams in flight at the restart
  drop; the CLIs treat that as a transport error and retry. Rotating
  `token.key` invalidates every outstanding token.

## 3.2 Injection Modes

### Mode A: Direct Reverse Proxy (No TLS Interception)

Used when the CLI/bridge supports an explicit base URL, except for Anthropic
subscription leases (Mode B):

- `/proxy/anthropic/...` → `https://api.anthropic.com/...` (replaces opaque
  `x-api-key` or `Authorization: Bearer` with the leased Anthropic API key or
  OAuth access token; preserves SSE streaming). Only `api_key` leases are
  delivered with this base URL.
- `/proxy/openai/...` → `https://api.openai.com/...` (replaces opaque bearer
  with the leased OpenAI API key or ChatGPT token; preserves streaming
  `/v1/responses` and `/v1/chat/completions`).
- `/proxy/custom/<lease_id>/...` → forwards only to the leased `custom`
  account's `base_url` origin and path prefix (any request path outside that
  prefix is refused with `403 path_scope_denied`), injecting the leased API key.
  The URL is re-checked with `argus_core.custom_accounts.check_base_url`
  (http(s), no embedded credentials, query or fragment). Custom accounts are
  Mode A only and never terminate TLS in Mode B. Private and LAN addresses stay
  allowed, since custom and local endpoints usually live there; the guard
  against misuse is that a lease can reach only its own account's origin and
  path prefix, never a host named in the request.
- Local accounts (`local` provider) need no secret and continue using the local
  forwarder / validated endpoint directly.
- `/proxy/forge/<lease_id>/<owner>/<repo>.git/...` → a plain-http Gitea named by
  the lease's forge target, injecting HTTP Basic auth. A path outside the
  leased repository is `403 repo_scope_denied`.

Built in `proxy/reverse.py` (2b). The client presents the lease token where the
credential would go (`x-api-key`, `Authorization: Bearer` or Basic); the proxy
verifies it, checks the path lease id for `custom` and `forge`, resolves the
grant and applies `scopes.decide`: `400 path_rejected` for a bad path,
`403 repo_scope_denied` or `path_scope_denied` for a path outside the scope.
Nothing goes upstream on a refusal. It drops hop-by-hop headers, the client's own
credentials (`Authorization`, `x-api-key`, `Cookie`, `Proxy-Authorization`) and
`Host`, and injects the leased secret. Request and response bodies, SSE and
chunked included, stream in 64 KB pieces with no buffering. Upstream 401, 403
and 429 pass through unchanged and are counted per lease; the proxy never
refreshes OAuth. A missing or rejected lease token gets `401` with
`WWW-Authenticate: Basic realm="argus"`: git sends the credentials in its remote URL
only after a challenge names a scheme. Mode A does not relay websocket upgrades (codex
falls back to `POST /v1/responses`); the CONNECT handler (Mode B) relays a `GET`
`Upgrade: websocket` that passes the same scope check, with the credential injected,
and after the `101` copies bytes both ways until either side closes. Reverse routes take origin-form targets only; an
absolute-form target gets `404 proxy_route_not_found`. Providers without a direct
base-URL route, and Anthropic subscription leases, get an empty credential and a token
with no `base_url`. OpenAI ChatGPT (`subscription`) proxy leases are the exception:
`delivered()` strips secrets but must carry only `chatgpt_workspace_id` (validated
non-secret routing id from the stored `auth.json`; `tokens.account_id` and the
`id_token` claim must agree). Missing, blank, sentinel, or mismatched ids refuse the
lease with `409 codex_workspace_routing` in the same write transaction as `lease()`
and `POST /api/tasks/claim` proxy delivery (reserved, held engine, and execution
chain tuples). The native worker mirrors that id into the
sentinel `~/.codex/auth.json` so Codex routing discovery matches the injected token
([Codex accounts](codex-accounts.spec.md)).

**Anthropic subscriptions are Mode B only.** A task container always has `HTTPS_PROXY`
set, and Claude Code 2.1.296 with an `http://` `ANTHROPIC_BASE_URL` on the proxy then
sends `POST http://<proxy>/proxy/anthropic/v1/messages` in absolute form. The reverse
handler answers `404` before authentication or any upstream call, and the CLI reports it
as a model that was not found. So `delivered()` gives an `anthropic` `subscription`
lease no `base_url`, and the worker wires the sentinel login through CONNECT.

Which CLIs honour a base URL, and for which endpoints, is measured in §4.1: `claude`
honours `ANTHROPIC_BASE_URL` for `/v1/*` only; `codex` ignores `OPENAI_BASE_URL` and
needs `openai_base_url` in `~/.codex/config.toml`; `opencode` honours the custom
`base_url`.

### Mode B: Scoped HTTPS CONNECT Proxy (Sentinel Swap)

Used for CLIs and Git operations that pin upstream HTTPS origins:

- Argus generates a per-install private root CA (`proxy/ca.py`) under
  `$ARGUS_CREDENTIAL_PROXY_CA_DIR` (default `<data_dir>/proxy-ca/`): `ca.key`
  (mode `0600`, never leaves the directory) and `ca.pem` (public, mounted
  read-only into task containers via `SSL_CERT_FILE` / `NODE_EXTRA_CA_CERTS` /
  `GIT_SSL_CAINFO`). The CA carries a critical X.509 `nameConstraints` extension
  whose `permittedSubtrees` list only the credential hosts of §3.3 (the fixed
  provider hosts plus the hosts of active forge integrations at issue time), so a
  leaked CA key cannot impersonate any other site. DNS constraints also permit
  subdomains of a listed name. On each start the proxy compares the desired host
  set with the certificate on disk and reissues the CA on a difference, logging
  the added and removed hosts. A forge host added while the API runs is not
  covered until the next restart: it gets an opaque tunnel, never MITM or
  injection.
- Leaf certificates come from a `LeafIssuer` (`CryptographyLeafIssuer`): ECDSA
  P-256, SAN for the one host, `serverAuth`, 24 h validity, cached per hostname
  (LRU of 256, renewed an hour before expiry), TLS 1.2 minimum, ALPN `http/1.1`
  only. Phase 2 kept these parameters (§4.3).
- The CONNECT credential is stateless: the user is the agent id and the password
  is `base64url(HMAC-SHA256(token.key, "connect:" + agent_id))` under the same
  per-install key as lease tokens, with a domain-separating prefix so a lease
  token's mac never doubles as a CONNECT password. The proxy recomputes and
  compares in constant time (`407 proxy_auth_required` otherwise). The credential
  is valid only while the agent holds at least one active lease, read from the
  database on every `CONNECT` and on every request inside a tunnel; a revoked
  lease fails closed on the next request.
- A CLI that ignores those variables cannot use Mode B. Every CLI measured in
  §4.2 trusted the mounted CA. Workers also set `NODE_USE_ENV_PROXY=1` (Node's
  built-in `fetch` ignores `HTTPS_PROXY` without it) and
  `GIT_HTTP_PROXY_AUTHMETHOD=basic`. `CONNECT` is accepted as HTTP/1.1 or
  HTTP/1.0 (Python up to 3.11 sends 1.0); requests inside a tunnel are HTTP/1.1.
- Each task container receives `HTTPS_PROXY=http://<lease_proxy_user>:<lease_proxy_pass>@<proxy_host>:<proxy_port>`
  (scoped to that task container's active leases) plus non-secret **sentinel**
  files/env vars matching each CLI's expected shape (identical to today's
  sentinel contract in `cursor-accounts.spec.md`, `google-accounts.spec.md`, and
  `muse-accounts.spec.md`).
- On `CONNECT <host>:443`:
  - If `<host>` is **not** in the active leases' allowed host set (or the CA does
    not cover it), the proxy tunnels opaque TCP without MITM — no certificate
    change, no injection, and no network policy of its own — so it **never**
    injects a credential.
  - If `<host>` **is** an allowed credential target for that lease, the proxy
    terminates TLS with an on-the-fly leaf cert signed by the per-install CA,
    checks the request path against the lease's path allowlist, replaces the
    sentinel header/token with the real secret, and forwards upstream over
    verified TLS over HTTP/1.1, streaming bodies in both directions. Refusals:
    `403 path_scope_denied`, `400 path_rejected` (normalization failure),
    `403 repo_scope_denied`, `401 proxy_lease_inactive`; none carries a
    credential, and `/auth/exchange_user_api_key` is never allowed through.

## 3.3 Per-Provider Scoping Rules

| Provider / Engine | Mode | Allowed Host & Path Scope | Secret Material Injected |
| --- | --- | --- | --- |
| **Anthropic (`claude`)** | Reverse proxy (`api_key`); CONNECT (`subscription`) | `api.anthropic.com` (`/v1/*`) | API key (`x-api-key`) or OAuth bearer (`Authorization`); refresh token never leaves `SecretStore`. |
| **OpenAI (`codex`)** | Reverse proxy (preferred) or CONNECT | `api.openai.com` (`/v1/*`), `chatgpt.com` (`/backend-api/*` for subscription logins) | API key or ChatGPT access token; refresh token never leaves `SecretStore`. |
| **Custom (`opencode`, `codex`, `dsh`, bridge)** | Reverse proxy | Account's validated `base_url` only | API key (`Authorization: Bearer`). |
| **Local** | Direct / bridge | Validated local `base_url` | None (no secret). |
| **Cursor (`agent`)** | CONNECT (sentinel `auth.json`) | `api2.cursor.sh` (`/agent.v1.*`, `/aiserver.v1.*` only; `/auth/exchange_user_api_key` stays host/control-plane only) | Exchanged or imported `accessToken`; `refreshToken` and `CURSOR_API_KEY` never leave Argus. Rejects within 5-minute expiry margin. |
| **Google (`agy`)** | CONNECT (sentinel) | Exact Gemini / Antigravity API hosts & paths per [Google accounts](google-accounts.spec.md) | Gemini API key or refreshed OAuth `access_token`; `refresh_token` never leaves Argus. Rejects within 5-minute expiry margin. |
| **Muse (`muse`)** | CONNECT (sentinel) | Meta Muse API host & paths per [Muse accounts](muse-accounts.spec.md) | `META_API_KEY` or `oauth_token`. |
| **GitHub / Gitea (Forge)** | CONNECT (Git HTTPS & API) | Exact forge host + `/<owner>/<repo>.git/*` (and exact repo API paths for `argus-github-api` / `argus-gitea-api`) | Leased repository/forge token; requests to any other owner/repo receive `403 repo_scope_denied` without credential injection. |

What each CLI sends beyond these scopes (§4.1, §4.2): `claude` also calls
`api.anthropic.com/api/*` and `/mcp-registry/*`, which are refused and do not stop
a run; `codex` with an API key calls `chatgpt.com /backend-api/codex/models`,
which only a ChatGPT-login lease covers; the Muse scope is the whole of
`api.meta.ai`, so `/muse-code/telemetry/logs` gets the credential; Cursor also
uses `api3.cursor.sh`, which is not a credential host. Proxy-side owner decisions
1–8 are recorded under Open items; decisions 9–13 are in
[native worker](native-worker.spec.md) §4 and §3.8.

### Git path scoping

Forge requests are matched after normalization, never on the raw path:

- Percent-decode once, then reject any path that still contains `%`, `..`,
  `//`, a backslash, a `?` or `#` (only a decoded `%3F` or `%23` can bring one
  into a path), a control character or a non-ASCII character
  (`400 path_rejected`, no credential injected). The proxy forwards the
  normalized path, never the raw one. The same normalization applies to every
  credential host in the table, not only forges.
- Strip one trailing `.git` from the repository segment; GitHub serves smart
  HTTP with or without it (`/<owner>/<repo>.git/info/refs` and
  `/<owner>/<repo>/info/refs`).
- Compare `owner/repo` case-insensitively. Argus lowercases forge identities
  for GitHub and Gitea alike everywhere else (`tasks.delivery.parse_repository`,
  the forge check), so there is no separate Gitea rule today; the scope carries
  a `fold_case` switch that a case-sensitive Gitea would turn off.
- Allow only the smart-HTTP endpoints (`info/refs`, `git-upload-pack`,
  `git-receive-pack`) plus the exact repository API prefix
  (`/repos/<owner>/<repo>/`).
- On a repository whose merge queue is on `land` ([merge queue](merge-queue.spec.md) 3.8)
  the operation is checked too, in `proxy/merge_guard.py` for both modes. API writes are an
  allowlist by method and path. A `git-receive-pack` body is read up to the end of its ref
  updates (64 KB at most) before anything goes upstream; the pack after them still
  streams. A refusal is `403 merge_queue_only`, which git prints as an HTTP 403; a push
  that cannot be read, a compressed one included, is `400 bad_request`. A settings change
  evicts the cached repository leases, so the rule applies from the next request.
- Git LFS hosts are not credential targets; LFS objects are out of scope until
  a project needs them.
- A Gitea served over plain `http://` is reached through Mode A
  (`/proxy/forge/<lease_id>/...`, set as the remote's `url.<base>.insteadOf`)
  rather than CONNECT, with the same normalization.

## 3.4 Binding, Security, and Observability

- **Off unless a native worker needs it:** Controlled by
  `ARGUS_CREDENTIAL_PROXY_BIND` (default unset = disabled). The launcher sets
  it, whenever it sets up a native worker on the API host, as the container's
  own address (resolved by `deploy/entrypoint.sh` from a port the launcher
  passes) and sets `ARGUS_CREDENTIAL_PROXY_ADVERTISE` to the published bridge
  address (e.g. `172.17.0.1:10256`); installs without native workers never open
  it. Never `0.0.0.0`. Docker Desktop is refused ([native worker](native-worker.spec.md) §4, decision 9).
- **Co-located workers only:** Because the bind address is a local bridge,
  task containers on a remote Docker host cannot reach the proxy. Remote
  native workers are unsupported for now (§3.6).
- **Zero secret leakage in logs/metrics:** Structured logs and Prometheus
  metrics record `(lease_id, provider, mode, upstream_host, status_code,
  latency_ms)` only. When the proxy itself answers `502`, the log also carries
  `proxy_error_code` (`upstream_unreachable`, `upstream_error`, or Mode A's
  `upstream_unavailable`) and `exception_type` (the caught exception's class
  name, never its message). Request/response headers (including
  `Proxy-Authorization` values), query strings, bodies, TLS session details, and
  exception messages are never logged.
- **Mode B TLS handshake failure (`495`):** After `200 Connection Established`,
  Mode B runs `start_tls` with the proxy-issued leaf. When that handshake fails
  (`ssl.SSLError` or `OSError`), the proxy records internal status code **495**
  (`TLS_HANDSHAKE_FAILED`) in observations, metrics, and structured logs only —
  not as an HTTP response on the CONNECT tunnel (the client already received
  `200`; wire behaviour is unchanged). Typical cause: the worker did not trust
  the per-install CA (`SSL_CERT_FILE` / mounted `ca.pem`). Logs use message
  `credential proxy request` at `WARNING` with `from_upstream=false`.
- **CONNECT structured fields:** Every Mode B `CONNECT` observation (including
  `495`) adds log/metric fields beyond the base tuple:
  - `peer_addr` / `peer_port` — TCP client of the CONNECT (from socket
    `peername`).
  - `proxy_auth_present` — whether a `Proxy-Authorization` header was present
    (`true`/`false`), never its scheme or credential.
  - `lease_id` / `provider` — after successful CONNECT proxy authentication, the
    lease chosen for that authority (`_observed_grant`); `-` when CONNECT
    credentials were missing, invalid, or no active lease resolved yet (for
    example `407`).
  - `tls_error_type` — on `495` only: a sanitized failure label, either the
    exception class name or `Class:REASON` when `ssl.SSLError.reason` is a short
    uppercase token (`^[A-Z][A-Z0-9_]*$`); never the exception message or cert
    material.
- **No network calls inside DB transactions:** Lease lookup is a read (cached
  in memory, evicted on lease events after `Database.write()` commits) and never
  holds a SQLite lock across upstream I/O.
- **Rate-limit and auth-rejection visibility:** The proxy surfaces upstream
  `401`/`403`/`429` counts per lease in metrics so failover and auth-health
  diagnostics stay observable without inspecting secrets.

## 3.5 Way Back and Transition

- Turning off `ARGUS_CREDENTIAL_PROXY_BIND` cleanly disables the listener;
  worker preflight checks report `credential_proxy_disabled` clearly.
- OneCLI cleanup (`fleet/onecli_cleanup.py`, `ARGUS_ONECLI_CLEANUP_*`,
  `onecli_url_ok`) and NanoClaw were removed in Phase 6, and
  [OneCLI cleanup](onecli-cleanup.spec.md) is marked `superseded` by this spec.
  `argus worker remove --purge` retains self-contained cleanup of leftover
  `argus-onecli*` containers, network, and volumes from older installs.

## 3.6 Where the Proxy Runs

The proxy runs inside `apps/api` and serves workers on the API host only.

- Every worker's model streams, git packs and, in Mode B, its other egress
  pass through the API event loop, and an API restart drops the streams in
  flight. This is accepted: lease material stays in the process that already
  holds the `SecretStore`, no lease-material endpoint exists, and no decrypted
  secret leaves the API host.
- Remote Docker hosts cannot reach the proxy, so remote native workers are
  unsupported for now (see [native worker](native-worker.spec.md) §4).
- A proxy inside each host-native `argus-worker` supervisor, fetching lease
  material from the API over its `ARGUS_AGENT_TOKEN` channel, is rejected for
  now: it would put decrypted secrets on the worker host and add a
  lease-material endpoint. It serves remote hosts and isolates load, so revisit
  it only if remote native workers become a requirement.

# 4. Open Questions

The Phase 2 questions are answered below per engine; what is still open is under
Open items. Measured on 2026-12-09 with the offline harness (`make proxy-harness`, runbook
`packages/worker-tools/security/CREDENTIAL-PROXY-RUNBOOK.md`): each installed CLI ran
one bounded prompt (or one git or API call) with a clean HOME, the worker environment
(`HTTPS_PROXY`, the CA through `SSL_CERT_FILE` / `NODE_EXTRA_CA_CERTS` /
`GIT_SSL_CAINFO`, `NODE_USE_ENV_PROXY=1`, `GIT_HTTP_PROXY_AUTHMETHOD=basic`) and a lease
token or sentinel, through the real proxy. Credential hosts were answered by loopback
fake upstreams with canned responses; every other host was a real opaque tunnel.
Versions: `claude` 2.1.296, `codex` 0.162.1, `opencode` 1.18.27, Cursor `agent`
2026.10.16, `agy` 1.5.12, `muse` 1.4.25, `git` 2.39.5. No run leaked a stand-in secret
into its output, environment or files, and no CLI refused the proxy CA. Everything below
is **offline only**: no engine has been verified against a real provider yet (the live
step is `proxy-live-smoke.sh`, runbook step 3, an operator step).

Reproduce one row with `make proxy-harness ARGS="--scenario <name> --out /tmp/h.json"`.
"Injected" means the request reached the fake upstream carrying the leased secret;
"refused" is the proxy's own `403 path_scope_denied`; "tunnelled" is an opaque CONNECT
with no credential.

## 4.1 Base URL coverage (Q1)

| Engine (scenario) | Honoured for | Bypasses the base URL (what the proxy does) |
| --- | --- | --- |
| `claude`, API key and OAuth (`claude-api-key-mode-a`, `claude-oauth-mode-a`) | `POST /v1/messages` via `ANTHROPIC_BASE_URL`, injected; exit 0 | `api.anthropic.com` over CONNECT: `GET /api/claude_cli/bootstrap`, `GET /api/claude_code_penguin_mode`, `GET /mcp-registry/v0/servers`, `POST /api/eval/sdk-*`, `POST /api/event_logging/v2/batch`; all refused, the run still succeeds |
| `claude`, OAuth Mode B (`claude-oauth-mode-b`) | none needed: `/v1/messages` injected over CONNECT; exit 0 | as above, plus `GET /api/claude_code/policy_limits` and `/api/claude_code/settings`, refused |
| `codex`, API key (`codex-api-key-mode-a`) | **`OPENAI_BASE_URL` is ignored**; requests go to `api.openai.com` over CONNECT, where Mode B injects | `GET /backend-api/codex/models` to `chatgpt.com` through an opaque tunnel **carrying the lease token** as its bearer |
| `codex`, API key with `openai_base_url` in `~/.codex/config.toml` (`codex-api-key-config-mode-a`) | `/v1/responses` through `/proxy/openai`, injected; exit 0; the `chatgpt.com` call is gone | websocket `GET /v1/responses` is tried first and falls back to `POST` |
| `codex`, ChatGPT login Mode B (`codex-chatgpt-mode-b`) | every `chatgpt.com/backend-api/*` call injected (`codex/models`, `plugins/featured`, `ps/plugins/*`, `wham/accounts/check`, `wham/settings/user`, `codex/analytics-events/events`, `ps/mcp`) | the offline harness still writes a sentinel `auth.json` without a real workspace id, so the run stops at "selected workspace missing from routing discovery" (canned answer) and the model call is not reached; production native delivery requires `chatgpt_workspace_id` on the proxy lease |
| `codex`, ChatGPT with `chatgpt_base_url` (`codex-chatgpt-base-url`) | every `/backend-api/*` call except one | `GET /backend-api/codex/models` still goes to `chatgpt.com` (Mode B injects it) |
| `opencode`, custom account (`opencode-custom-mode-a`) | `POST /v1/chat/completions` through `/proxy/custom/<lease>/`, injected; exit 0 | `models.opencode.ai /api.json`, `registry.npmjs.org /@opencode-ai%2fplugin`, tunnelled |
| `git`, Gitea over plain http (`git-gitea-mode-a`) | `info/refs` and `git-upload-pack` through `/proxy/forge/<lease>/`, injected; exit 0 | none |

Every codex scenario also tunnels, with no credential: `ab.chatgpt.com POST
/otlp/v1/metrics`, `api.github.com /repos/openai/plugins*`, `github.com
/openai/plugins.git/info/refs` and `chatgpt.com /backend-api/plugins/*`.

The harness serves the proxy on `127.0.0.1`, which its `NO_PROXY` lists, so the Mode A
rows do not cover a client that reaches the reverse routes through `HTTPS_PROXY`
(§3.2, Anthropic subscriptions).

## 4.2 Mode B CA trust (Q2)

Each run set all three trust variables, and every CLI below completed TLS through the
proxy's leaves; which variable each one reads was not isolated (Node CLIs document
`NODE_EXTRA_CA_CERTS`, `git` reads `GIT_SSL_CAINFO`).

| Engine (scenario) | Runtime | Injected | Outcome |
| --- | --- | --- | --- |
| `claude` (`claude-oauth-mode-b`) | Node | `/v1/messages` | exit 0 |
| `codex` (`codex-chatgpt-mode-b`) | Rust | `chatgpt.com /backend-api/*` | stops offline, see 4.1 |
| Cursor `agent` (`cursor-mode-b`) | Node | `api2.cursor.sh /aiserver.v1.*`: `DashboardService` (`GetMe`, `GetTeam*`, `GetUserPrivacyMode`, `ListMarketplaces`), `ServerConfigService/GetServerConfig`, `AnalyticsService/BootstrapStatsig` | stops at "unsupported content type application/json" (canned answer), so `/agent.v1.*` is not reached offline |
| `agy`, API key (`agy-api-key-mode-b`) | native | `generativelanguage.googleapis.com /v1beta/models/gemini-3.1-pro-preview:streamGenerateContent` | exits 3 on the canned stream |
| `agy`, OAuth (`agy-oauth-mode-b`) | native | `www.googleapis.com /oauth2/v2/userinfo`; `daily-cloudcode-pa.googleapis.com /v1internal*` (`loadCodeAssist`, `onboardUser`, `fetchUserInfo`, `fetchAvailableModels`, `listExperiments`, `retrieveUserQuotaSummary`) | loops on the canned answers until the harness timeout |
| `muse` (`muse-mode-b`) | native | `api.meta.ai`: `GET /muse-code/models`, `POST /muse-code/telemetry/logs`, `POST /v1/responses` | waits after the canned `/v1/responses` until the harness timeout |
| `git` on GitHub (`git-github-mode-b`) | libcurl | `info/refs`, `git-upload-pack` of the leased repository | exit 0; another repository (`git-github-other-repo-mode-b`) gets `403` with no credential |
| `argus-github-api` (`github-api-mode-b`) | Node, undici `ProxyAgent` | `api.github.com /repos/<owner>/<repo>/pulls` | exit 0 |

Two egress paths go around the proxy:

- **Node's built-in `fetch` ignores `HTTPS_PROXY`** unless `NODE_USE_ENV_PROXY=1`
  (Node 24); without it Cursor's `agent` reached `api2.cursor.sh` directly. Workers
  must keep setting it.
- **Cursor's HTTP/2 client connects directly to `api3.cursor.sh:443`** even with the
  variable set (seen as a direct socket of the CLI). Its credential never passes the
  proxy, so with a sentinel it cannot authenticate; what `api3` serves is not
  verifiable offline (live step).

Git needs `GIT_HTTP_PROXY_AUTHMETHOD=basic`: with libcurl's default its first
`CONNECT` goes out without credentials and gets `407`.

## 4.3 Leaf issuer (Q3)

`CryptographyLeafIssuer` is kept as built: ECDSA P-256, the one host as its only SAN
(no wildcard), `serverAuth`, `notBefore` five minutes back so a client clock up to five
minutes behind still accepts it, 24 h validity, renewed an hour before it lapses, LRU of
256 hosts, and concurrent handshakes for one host share the cached leaf. Tests:
`test_leaf_names_one_host_and_tolerates_client_clock_skew`,
`test_leaf_cache_and_renewal`, `test_concurrent_handshakes_share_one_cached_leaf`. Every
CLI in 4.2 accepted the leaves (no TLS refusal from any client).

## 4.4 Credential isolation

`make credential-isolation ARGS=--self-test` (also `acceptance.py
--credential-isolation`) runs the proxy against a workload wired like a worker and
checks: no secret in the given environment, in any `/proc/*/environ`, or in HOME and the
CA mount (and no CA key there); an unleased host (CA-covered `api.openai.com` and an
uncovered one) and another provider's Mode A route get no credential; another repository
on the leased forge gets `403` and no credential; a revoked lease fails on the next
request for a Mode A token (`401`) and inside an already open CONNECT tunnel. Each check
has a positive control and a `--break` mode that must make it fail (for example `--break
revoke` leaves the resolver's grant in place, and the revoked tunnel then still gets
`200` and reaches the upstream). CI runs it with a local process tree (`python` job) and
inside `argus-worker-agent:ci` (`worker-agent` job).

- **Unresolved follow-ups (kept open, non-blocking):**
  - **API-key Claude through `HTTPS_PROXY`:** `api_key` leases use the reverse
    base URL while `HTTPS_PROXY` is set and the proxy address is not in the
    worker's `NO_PROXY`; whether Claude Code sends absolute-form requests on
    that path has not been measured live.
  - **Two Anthropic leases on one agent:** CONNECT picks a lease by host and
    path (not sentinel); if one agent holds two active leases for
    `api.anthropic.com` (an Anthropic harness with a Claude executor), tunnelled
    requests receive the first by lease time and id.
  - **Which trust variable each CLI reads:** each CLI in §4.2 received all three
    CA variables (`SSL_CERT_FILE`, `NODE_EXTRA_CA_CERTS`, `GIT_SSL_CAINFO`);
    individual variable sensitivity was not isolated.

# 5. Constraints

- **[Single node](single-node.spec.md):** Runs as an optional in-process asyncio
  server in `apps/api` (off by default); zero external services or databases.
- **Security parity:** Must pass every credential-isolation assertion in
  `packages/worker-tools/security/credential_isolation.py` (§4.4; also
  `acceptance.py --credential-isolation`): no raw secret in container env,
  `/proc`, or mounted files; wrong-host and wrong-repo requests never receive
  injected credentials; revoked lease tokens fail immediately.
- **Streaming:** Must stream SSE and chunked HTTP/1.1 responses without full
  response buffering so live logs, long model turns, and large git packs do not
  stall or spike API memory.
- **Lifecycle supervision:** The proxy server task is registered with Argus's
  existing background loop supervisor (`ops.py`) and shuts down cleanly on
  lifespan exit.

# 6. Implementation Consequences

- **New package:** `apps/api/src/argus_api/proxy/` (`server.py`, `tokens.py`,
  `scopes.py`, `resolver.py`, `wiring.py`, then `ca.py`, `reverse.py`,
  `connect.py`).
- **Config & wiring:**
  - `apps/api/src/argus_api/config.py`: `credential_proxy_bind`,
    `credential_proxy_ca_dir`, `google_refresh_interval_s`.
  - `apps/api/src/argus_api/main.py`: start/stop proxy listener and the
    `google_refresh` loop when configured.
  - `apps/api/src/argus_api/accounts/service/`: mint proxy token on lease grant,
    revoke on `release`, `exhausted`, `auth_rejected`, `delete_account` and the
    end of the task's claim.
  - `apps/api/src/argus_api/accounts/routes.py`: return opaque proxy token
    fields on `AccountLease` (`proxy.token`, `proxy.base_url`, empty
    `credential`, never raw secrets) when the request opts in with
    `credential_delivery: "proxy"`; `409 credential_proxy_disabled` when the proxy
    is off.
- **Launcher (`deploy/argus`):** Starts `argus` with `ARGUS_CREDENTIAL_PROXY_PORT`
  and `ARGUS_CREDENTIAL_PROXY_ADVERTISE` (on Linux Engine; Docker Desktop
  refused) with no OneCLI or PostgreSQL containers.
- **Retired in Phase 6:** `apps/api/src/argus_api/fleet/onecli_cleanup.py`,
  `ARGUS_ONECLI_CLEANUP_*`, `onecli_url_ok`, all seven NanoClaw OneCLI
  sentinel adapters, and [OneCLI cleanup](onecli-cleanup.spec.md) (marked
  `superseded`).

## Shipped implementation notes

Phases 2a–2d, 3e, and 6 are built and shipped: tokens, scopes, config, lease
resolver, Mode A reverse proxy, Mode B CA + `CryptographyLeafIssuer` + CONNECT
handler (with `495` TLS-handshake telemetry and WebSocket upgrade relay),
Cursor `api_key` exchange (`proxy/cursor_exchange.py`), `google_refresh`
background loop (`accounts/google_refresh.py`), repository leases
(`repository_leases`, migration `0105`), claim proxy delivery + `GET /api/proxy/ca.pem`,
host-launcher wiring (`deploy/argus`), and Phase 6 removal of NanoClaw and
OneCLI cleanup.

### Design notes & owner decisions (Dec 9, 2026, Pedro)

- **Claude extra paths.** Keep refusing `api.anthropic.com/api/*` and
  `/mcp-registry/*`; `/v1/*` is enough and offline runs succeed without the
  extra paths.
- **Codex base URL.** Write `openai_base_url` into `~/.codex/config.toml`
  pointing at the leased `/proxy/openai` route ([native
  worker](native-worker.spec.md) §3.4), or run API-key Codex in Mode B; do not
  rely on `OPENAI_BASE_URL`.
- **Cursor direct egress.** Accept that `api3.cursor.sh` connects over HTTP/2
  outside the proxy (§4.2); it is not a credential host and receives no
  injection.
- **Muse and Agy telemetry.** Keep today's scope: Muse at `api.meta.ai` `/`
  (including `/muse-code/telemetry/logs`); Agy may tunnel `play.googleapis.com
  /log` without a credential. Narrow Muse after a live run yields the full path
  list.
- **Websocket.** Mode A does not relay websocket upgrades (Mode B does); Codex
  falls back to `POST /v1/responses` and that is enough.
- **Lease expiry.** No separate maximum age for proxy leases; they end on the
  existing lease end paths (§3.1).
- **Forge host added at runtime.** Accepted: the CA host set is fixed at API
  start; a forge integration added while the API runs is an opaque tunnel until
  the next API restart (no live CA reissue).
- **Inferred scope rules.** Gitea repository API under
  `/api/v1/repos/<owner>/<repo>[/...]` on the git host; GitHub and Gitea API
  forms allow bare `/repos/<owner>/<repo>`; `chatgpt.com` `/backend-api/*`
  applies only to ChatGPT-login `openai` accounts.
- **Cursor `api_key` exchange.** The resolver trades the key for a short-lived
  access token in the control plane (`proxy/cursor_exchange.py`): `POST
  https://api2.cursor.sh/auth/exchange_user_api_key`, key as bearer, empty JSON
  body, 15 s timeout, one retry on a network error, timeout, `429` or `5xx`.
  The answer's `accessToken` must be a JWT with an `exp` beyond the 5-minute
  margin; the refresh token is dropped. Cached in memory per account,
  single-flight, keyed beside the API key; refusals return
  `401 proxy_credential_unavailable`. The exchange path stays refused to the
  container (`path_scope_denied`).
- **Repository leases.** `POST /api/tasks/{id}/integrations/{integration_id}/credential`
  with `credential_delivery: "proxy"` records a `repository_leases` row
  (migration `0105`) and returns a `ForgeProxyLease` with a proxy token, never
  the forge token. Release, rotate, revoke, update, and delete evict it.
- **Opaque tunnel reach.** Mode B `CONNECT` tunnels only port `443` (unless the
  target matches an active lease's credential host) and refuses loopback,
  link-local/metadata, private, multicast, and reserved IP targets with
  `403 tunnel_target_denied`.
- **Proxy delivery on claim & CA distribution.** `POST /api/tasks/claim` accepts
  `credential_delivery: "proxy"`; `GET /api/proxy/ca.pem` serves the public CA
  certificate; `ARGUS_CREDENTIAL_PROXY_ADVERTISE` separates the advertised
  `host:port` from `ARGUS_CREDENTIAL_PROXY_BIND` for containerized APIs.
- **Unresolvable lease on CONNECT.** A lease that cannot resolve has unknown
  hosts, so a `CONNECT` to its host falls back to an opaque tunnel; inside an
  already terminated tunnel the request gets `401` with the resolver's code.

## Verification boundary

- Commands:
  - `uv run pytest apps/api/tests/test_credential_proxy.py apps/api/tests/test_credential_proxy_connect.py apps/api/tests/test_google_refresh_loop.py apps/worker/tests/test_mode_a_e2e.py apps/worker/tests/test_mode_b_e2e.py`
  - `make credential-isolation ARGS=--self-test` (CI `python` job), and with
    `--image argus-worker-agent:ci` (CI `worker-agent` job)
  - `make proxy-harness ARGS="--out /tmp/harness.json"` (installed CLIs)
  - `uv run pytest scripts/test_launcher.py` (launcher proxy bind/advertise and
    Docker Desktop refusal)
- Verified:
  - Against fake local upstreams: reverse routes, secret injection and
    stripping, revocation, scope refusals, streaming, WebSocket upgrade over
    CONNECT, `495` TLS-handshake telemetry, metrics and logs without secrets,
    each lease-ending path, Cursor `api_key` exchange, Google OAuth refresh
    loop, repository leases, CONNECT mode, and the leaf issuer.
  - The credential isolation properties of §4.4, each also shown to fail when
    broken, both locally and inside `argus-worker-agent:ci`.
  - Each CLI in §4 through the proxy against fake upstreams (offline), plus
    end-to-end native worker Mode A and Mode B wiring (`test_mode_a_e2e.py`,
    `test_mode_b_e2e.py`) and launcher proxy wiring (`scripts/test_launcher.py`).
  - Live deployment smoke: live single-node install upgraded to `v0.40.0` /
    `v0.41.0` running `native-worker` through the Credential Proxy (owner smoke
    test passed).
- Not verified:
  - Full live-provider smoke across every engine (`cursor`, `agy`, `muse`,
    `opencode`, `codex`, `claude`) and live OAuth refresh against real external
    provider endpoints (operator step in
    `packages/worker-tools/security/CREDENTIAL-PROXY-RUNBOOK.md`, layer 3).
  - API-key Claude with `HTTPS_PROXY` unset from `NO_PROXY` and concurrent dual
    Anthropic leases on one agent (§4).
