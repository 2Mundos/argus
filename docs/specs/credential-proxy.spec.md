---
status: draft
created: 2026-12-08
updated: 2026-12-09
---

# Credential proxy (replacing OneCLI)

# 1. Purpose and Scope

Today Argus isolates provider and forge credentials from worker containers
through OneCLI 1.42.0 (`ghcr.io/onecli/onecli:1.42.0`) backed by PostgreSQL 18
(`postgres:18-alpine`), plus an opt-in cleanup loop
([OneCLI cleanup](onecli-cleanup.spec.md)) and seven provider-specific sentinel
stub adapters in `integrations/nanoclaw/` (`argus-{agy,claude,codex,copilot,cursor,muse,opencode}-stub.ts`). OneCLI is pinned to 1.42.0 because
1.43+ dropped the secret-assignment API Argus relies on, and its PostgreSQL
sidecar is the only external database anywhere in a standard single-node Argus
install ([single node](single-node.spec.md)).

This spec defines an **Argus-owned, lease-scoped Credential Proxy** with no credential store of its own
(`apps/api/src/argus_api/proxy/`) that replaces OneCLI 1.42 and PostgreSQL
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
     and subscription CLIs where base-URL override is unavailable).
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
  in Argus's existing control-plane refresh paths (such as
  `accounts/google_refresh.py`) before leasing; the proxy reads the current
  decrypted lease material and fails closed if expired.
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

Used whenever the CLI/bridge supports an explicit base URL:

- `/proxy/anthropic/...` → `https://api.anthropic.com/...` (replaces opaque
  `x-api-key` or `Authorization: Bearer` with the leased Anthropic API key or
  OAuth access token; preserves SSE streaming).
- `/proxy/openai/...` → `https://api.openai.com/...` (replaces opaque bearer
  with the leased OpenAI API key or ChatGPT token; preserves streaming
  `/v1/responses` and `/v1/chat/completions`).
- `/proxy/custom/<lease_id>/...` → forwards only to the leased `custom`
  account's `base_url` origin, injecting the leased API key. The URL is
  re-checked with `argus_core.custom_accounts.check_base_url` (http(s), no
  embedded credentials, query or fragment). Private and LAN addresses stay
  allowed, since custom and local endpoints usually live there; the guard
  against misuse is that a lease can reach only its own account's origin,
  never a host named in the request.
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
refreshes OAuth. Providers without a direct base-URL route get an empty
credential and a token with no `base_url` (fail closed).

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
  only. These parameters are provisional until task 2d decides (§4).
- The CONNECT credential is stateless: the user is the agent id and the password
  is `base64url(HMAC-SHA256(token.key, "connect:" + agent_id))` under the same
  per-install key as lease tokens, with a domain-separating prefix so a lease
  token's mac never doubles as a CONNECT password. The proxy recomputes and
  compares in constant time (`407 proxy_auth_required` otherwise). The credential
  is valid only while the agent holds at least one active lease, read from the
  database on every `CONNECT` and on every request inside a tunnel; a revoked
  lease fails closed on the next request.
- A CLI that ignores those variables (for example a Rust or Go binary that
  bundles its own roots) cannot use Mode B; whether each Mode B CLI trusts the
  mounted CA is a Phase 2 check (§4).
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
| **Anthropic (`claude`)** | Reverse proxy (preferred) or CONNECT | `api.anthropic.com` (`/v1/*`) | API key (`x-api-key`) or OAuth bearer (`Authorization`); refresh token never leaves `SecretStore`. |
| **OpenAI (`codex`)** | Reverse proxy (preferred) or CONNECT | `api.openai.com` (`/v1/*`), `chatgpt.com` (`/backend-api/*` for subscription logins) | API key or ChatGPT access token; refresh token never leaves `SecretStore`. |
| **Custom (`opencode`, `codex`, `dsh`, bridge)** | Reverse proxy | Account's validated `base_url` only | API key (`Authorization: Bearer`). |
| **Local** | Direct / bridge | Validated local `base_url` | None (no secret). |
| **Cursor (`agent`)** | CONNECT (sentinel `auth.json`) | `api2.cursor.sh` (`/agent.v1.*`, `/aiserver.v1.*` only; `/auth/exchange_user_api_key` stays host/control-plane only) | Exchanged or imported `accessToken`; `refreshToken` and `CURSOR_API_KEY` never leave Argus. Rejects within 5-minute expiry margin. |
| **Google (`agy`)** | CONNECT (sentinel) | Exact Gemini / Antigravity API hosts & paths per [Google accounts](google-accounts.spec.md) | Gemini API key or refreshed OAuth `access_token`; `refresh_token` never leaves Argus. Rejects within 5-minute expiry margin. |
| **Muse (`muse`)** | CONNECT (sentinel) | Meta Muse API host & paths per [Muse accounts](muse-accounts.spec.md) | `META_API_KEY` or `oauth_token`. |
| **GitHub / Gitea (Forge)** | CONNECT (Git HTTPS & API) | Exact forge host + `/<owner>/<repo>.git/*` (and exact repo API paths for `argus-github-api` / `argus-gitea-api`) | Leased repository/forge token; requests to any other owner/repo receive `403 repo_scope_denied` without credential injection. |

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
- Git LFS hosts are not credential targets; LFS objects are out of scope until
  a project needs them.
- A Gitea served over plain `http://` is reached through Mode A
  (`/proxy/forge/<lease_id>/...`, set as the remote's `url.<base>.insteadOf`)
  rather than CONNECT, with the same normalization.

## 3.4 Binding, Security, and Observability

- **Off unless a native worker needs it:** Controlled by
  `ARGUS_CREDENTIAL_PROXY_BIND` (default unset = disabled). The launcher sets
  it, to the Docker bridge address (e.g. `172.17.0.1:10256`) or loopback plus
  bridge, whenever it sets up a native worker on the API host; installs without
  native workers never open it. Never `0.0.0.0`.
- **Co-located workers only:** Because the bind address is a local bridge,
  task containers on a remote Docker host cannot reach the proxy. Remote
  native workers are unsupported for now (§3.6).
- **Zero secret leakage in logs/metrics:** Structured logs and Prometheus
  metrics record `(lease_id, provider, mode, upstream_host, status_code,
  latency_ms)` only. Request/response headers, query strings, and bodies are
  never logged.
- **No network calls inside DB transactions:** Lease lookup is a read (cached
  in memory, evicted on lease events after `Database.write()` commits) and never
  holds a SQLite lock across upstream I/O.
- **Rate-limit and auth-rejection visibility:** The proxy surfaces upstream
  `401`/`403`/`429` counts per lease in metrics so failover and auth-health
  diagnostics stay observable without inspecting secrets.

## 3.5 Way Back and Transition

- During Phases 2–5, the Credential Proxy coexists cleanly with OneCLI:
  `RuntimeKind.NANOCLAW` pools continue talking to OneCLI while
  `RuntimeKind.WORKER` pools use the Argus Credential Proxy.
- Turning off `ARGUS_CREDENTIAL_PROXY_BIND` cleanly disables the listener;
  worker preflight checks report `credential_proxy_disabled` clearly.
- In Phase 6, `fleet/onecli_cleanup.py` is deleted and
  [OneCLI cleanup](onecli-cleanup.spec.md) is marked `superseded` by this spec.

## 3.6 Where the Proxy Runs

The proxy runs inside `apps/api` and serves workers on the API host only.

- Every worker's model streams, git packs and, in Mode B, its other egress
  pass through the API event loop, and an API restart drops the streams in
  flight. This is accepted: lease material stays in the process that already
  holds the `SecretStore`, no lease-material endpoint exists, and no decrypted
  secret leaves the API host.
- Remote Docker hosts cannot reach the proxy, so remote native workers are
  unsupported for now and NanoClaw keeps serving them (see
  [native worker](native-worker.spec.md) §4).
- A proxy inside each host-native `argus-worker` supervisor, fetching lease
  material from the API over its `ARGUS_AGENT_TOKEN` channel, is rejected for
  now: it would put decrypted secrets on the worker host and add a
  lease-material endpoint. It serves remote hosts and isolates load, so revisit
  it only if remote native workers become a requirement.

# 4. Open Questions

- Which Mode B CLIs (`cursor` `agent`, `agy`, `muse`, and `codex` if it needs
  Mode B) honour `SSL_CERT_FILE` / `NODE_EXTRA_CA_CERTS`? A CLI with bundled
  roots needs Mode A or stays unsupported. (Verify in Phase 2.)
- Should the HTTPS CONNECT leaf-cert generator use Python's `cryptography`
  package (already a transitive dependency via `httpx`/TLS tooling or small
  explicit dependency in `apps/api/pyproject.toml`) with an in-memory LRU cache
  of short-lived (24 h) leaf certificates per hostname?
- Does `claude` with a subscription `setup-token` / `claudeAiOauth` document
  honour `ANTHROPIC_BASE_URL` cleanly for all endpoints (including telemetry /
  oauth checks), or does it require Mode B (CONNECT) for subscription accounts
  and Mode A (reverse proxy) for API-key accounts? (Must be verified in Phase 2
  before Phase 3 starts.)
- Does `codex` with a ChatGPT subscription login honour `OPENAI_BASE_URL` /
  `chatgpt_base_url` for all `/backend-api/*` calls, or require Mode B (CONNECT)?
  (Must be verified in Phase 2.)

# 5. Constraints

- **[Single node](single-node.spec.md):** Runs as an optional in-process asyncio
  server in `apps/api` (off by default); zero external services or databases.
- **Security parity:** Must pass every credential-isolation assertion in
  `security/acceptance.py` (no raw secret in container env, `/proc`, or mounted
  files; wrong-host and wrong-repo requests never receive injected credentials;
  revoked lease tokens fail immediately).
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
    `credential_proxy_ca_dir`.
  - `apps/api/src/argus_api/main.py`: start/stop proxy listener when configured.
  - `apps/api/src/argus_api/accounts/service/`: mint proxy token on lease grant,
    revoke on `release`, `exhausted`, `auth_rejected`, `delete_account` and the
    end of the task's claim.
  - `apps/api/src/argus_api/accounts/routes.py`: return opaque proxy token
    fields on `AccountLease` (`proxy.token`, `proxy.base_url`, empty
    `credential`, never raw secrets) when the request opts in with
    `credential_delivery: "proxy"`; `409 credential_proxy_disabled` when the proxy
    is off. NanoClaw responses are unchanged. `RuntimeKind.WORKER` arrives with
    the native worker (phase 3).
- **Launcher (`deploy/argus`):** Remove `argus-onecli`, `argus-onecli-db`
  (PostgreSQL 18), `argus-onecli-data`, `argus-onecli-pg`, and `onecli.env` in
  native mode; configure `ARGUS_CREDENTIAL_PROXY_BIND` instead.
- **Retired in Phase 6:** `apps/api/src/argus_api/fleet/onecli_cleanup.py`,
  `ARGUS_ONECLI_CLEANUP_*`, `onecli_url_ok`, and all seven NanoClaw OneCLI
  sentinel adapters.

## Progress and open items

Phase 2a (tokens, scopes, config, lease resolver, listener skeleton), 2b
(reverse handler, token mint and revoke on the lease paths, `AccountLease`
proxy fields, per-lease metrics) and 2c (the CA, leaf issuer and CONNECT
handler, `ca.py` and `connect.py`) are built. With the bind unset nothing is
opened and `proxy-ca/` is never written. Still missing (phase 2d and the
launcher): mounting the CA and the CONNECT credential into containers, the
launcher change and the OneCLI removal.

- **Lease expiry.** No lease TTL exists, so a proxy lease lasts until one of
  its end paths. Open question: whether proxy leases need a maximum age.
- **Forge routes.** The handler serves `/proxy/forge/...`, but repository leases
  are never issued yet, so the resolver cannot ground it until they are (2c).
- **Exhausted accounts.** The resolver keeps serving an active lease on an
  exhausted account; `exhausted()` ends proxy leases through `release`, which is
  what closes the route.
- **Unsupported providers.** google, cursor, muse and the like have no base-URL
  route in 2b: the lease carries no `base_url` and an empty credential. ChatGPT
  login `openai` accounts reach `api.openai.com` only.
- **Not resolvable yet.** A Cursor `api_key` account needs a network exchange
  for an access token, and repository leases are never issued today, so the
  resolver fails closed with `proxy_credential_unavailable` for both.
- **Forge host added at runtime.** The CA host set is fixed at start; a forge
  integration added while the API runs fails closed (opaque tunnel) until the
  next restart. Live reissue is not built.
- **Repository leases.** No lease source exists for repository accounts, so
  those leases fail closed (`proxy_credential_unavailable`); the forge
  injection forms (Basic on Git, `Bearer` on the GitHub API, `token` on the Gitea
  API) are exercised in tests with a stub resolver. Custom-account `base_url`
  hosts are not in the CA and are served by Mode A.
- **Opaque tunnel reach.** A tunnelled `CONNECT` can reach any `host:port` the
  API host can, including its loopback. No network policy is invented here; the
  owner decides whether the tunnel needs one.
- **Unresolvable lease on CONNECT.** A lease that cannot resolve has unknown
  hosts, so a `CONNECT` to its host falls back to an opaque tunnel; inside an
  already terminated tunnel the request gets `401` with the resolver's code.
- **Inferred scope rules to confirm.** A Gitea repository API lives under
  `/api/v1/repos/<owner>/<repo>[/...]` on the same host as Git; the GitHub and
  Gitea API forms allow the bare `/repos/<owner>/<repo>` path. The `chatgpt.com`
  scope applies only to a ChatGPT-login `openai` account.

## Verification boundary

- Commands:
  - Phase 0 (this draft): `python3 scripts/check_specs.py`,
    `python3 scripts/validate_docs.py`, `python3 scripts/check_paths.py --all`,
    `python3 scripts/validate_language.py`.
  - Phase 2 (when built): `pytest apps/api/tests/test_credential_proxy.py
    apps/api/tests/test_credential_proxy_connect.py`,
    `make check`, and bounded per-engine proxy smoke tests against real
    container CLIs.
- Verified:
  - Phase 0 verifies spec structure, frontmatter, index reachability, path
    policy, and English-only prose.
- Not verified:
  - Against fake local upstreams only (no real provider): reverse routes,
    secret injection and stripping, revocation, scope refusals, streaming,
    metrics and logs without secrets, and each lease-ending path; CONNECT mode
    likewise over loopback fake TLS upstreams. Reverse-proxy vs CONNECT behaviour
    for Claude subscription OAuth, Codex ChatGPT login, Cursor, Agy, Muse, and
    GitHub/Gitea HTTPS must be verified against the real CLIs in Phase 2.
