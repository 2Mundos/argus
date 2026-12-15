---
status: implemented
created: 2026-12-09
updated: 2026-12-15
---

# Structured Logging and Request Correlation Spec

Operational logging and lightweight request/attempt correlation across the API,
credential proxy, and native worker. Everything here follows
[lightweight single-node](single-node.spec.md): standard library only, no
required external log or trace collector, and safe by default with respect to
credentials.

# 1. Purpose and Scope

Operators and contributors debugging a failed claim, a stalled attempt, a proxy
rejection, or SQLite writer contention must be able to answer from process logs
alone:

- **When** an event happened (UTC timestamp on every line, in both API and
  worker).
- **Which** request, task, attempt, agent, lease, or background loop it belonged
  to, across `API ↔ Credential Proxy ↔ Native Worker`.
- **Why** a boundary rejected or skipped work (HTTP `4xx`/`5xx`, `204` claim
  miss, proxy refusal, account failover, or slow SQLite write).
- **How long** each phase of an HTTP request, MCP tool call, DB write, or worker
  attempt took.

Current gaps in the codebase:

- `deploy/Dockerfile.api` runs `uvicorn argus_api.main:app --port 8000` with no
  `--log-config`, and `apps/api` never configures root or `argus*` logging.
  Uvicorn attaches handlers only to `uvicorn` and `uvicorn.access`, so Python
  falls back to `lastResort` (`WARNING`+ without timestamps or logger names) and
  silently drops every `log.info()` across `apps/api` — including the
  credential-proxy request logs that `ProxyStats.observe()`
  (`apps/api/src/argus_api/proxy/server.py`) already emits.
- `apps/worker/src/argus_worker/cli.py` calls bare `logging.basicConfig()` (no
  timestamps) and worker logs do not consistently carry `task_id`, `attempt`,
  `agent_id`, or `lease_id`.
- There is no `X-Request-ID` propagation, no HTTP/MCP error or completion
  logging, and no SQLite slow-write warning.

## Surface coverage

| Surface | Decision |
| --- | --- |
| **Entry points** | Covers REST API, MCP (`/mcp`), credential proxy, supervised background loops, built-in orchestrator (`orchestrator_builtin`), and native worker (`apps/worker`). Legacy NanoClaw (`integrations/nanoclaw/`) is out of scope while retiring under [native worker](native-worker.spec.md). |
| **Engines** | Applies uniformly to Claude, Codex, Cursor, Copilot, Google (`agy`), Muse, custom, and local through `apps/worker`'s session adapters and relays. Raw engine stdout/stderr transcripts stay in [task live log](task-live-log.spec.md) and artifacts, never operational logs. |
| **Contracts** | **No REST, MCP, dashboard, or OpenAPI contract changes.** `X-Request-ID` is an HTTP header only; no request/response JSON shapes change. The dashboard does not ship browser logs. |
| **Operator control** | Controlled by `ARGUS_LOG_LEVEL` and `ARGUS_LOG_FORMAT` on the API and host-launched native worker (`deploy/argus` / `$ARGUS_HOME/worker.env`); no persisted state to roll back. |

# 2. Non-Goals

- External log aggregation, tracing backends, or telemetry SDKs (OpenTelemetry,
  Jaeger, Tempo, Loki, Promtail, Fluent Bit). Consistent with
  [single-node](single-node.spec.md) and [operations](operations.spec.md) §2,
  Argus emits clean structured lines to `stderr`; shipping and indexing them is
  the operator's stack.
- Distributed trace spans over W3C `traceparent` or an OTLP exporter in v1.
  Structured phase logs with `duration_ms` and shared IDs cover single-node
  debugging without a collector.
- Replacing the SQLite `events` table ([worker lifecycle](worker-lifecycle.spec.md)),
  [model observability](model-observability.spec.md), or
  [task live log](task-live-log.spec.md). Domain state history stays in SQLite;
  operational logs explain process behaviour around it.
- Changing any existing REST, MCP, or dashboard wire contract.

# 3. Decisions Made

## 3.1 Shared configuration (`argus_core.logging`)

One module in `packages/core/src/argus_core/logging.py`, using only the Python
standard library (`logging`, `contextvars`, `json`, `datetime`), configures
logging for both `apps/api` and `apps/worker`.

Two environment variables control output in both processes (validated at
startup; an empty or whitespace-only value means the default; an unrecognized
value refuses startup with a message naming the setting):

| Variable | Allowed values | Default | Notes |
| --- | --- | --- | --- |
| `ARGUS_LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING`, `ERROR` (case-insensitive) | `INFO` | `argus-worker -v` / `--verbose` overrides to `DEBUG`. |
| `ARGUS_LOG_FORMAT` | `text`, `json` (case-insensitive) | `text` | `text` is the default everywhere (local dev and container image); operators opt into `json` for log shippers. |

- **Destination:** `stderr` for all operational logs so stdout stays clean for
  CLI output and container log drivers capture one unified stream.
- **Root and uvicorn wiring:** `configure_logging()` installs one handler on the
  root logger at `ARGUS_LOG_LEVEL` and clears handlers on `uvicorn`,
  `uvicorn.access`, `argus`, `argus_api`, `argus_worker`, and `argus_core`
  (setting `propagate = True` on `uvicorn` and `uvicorn.error`), so every
  uvicorn and `argus*` record flows through the single root handler and
  formatter.
- **Disable duplicate uvicorn access logs:** Both `deploy/Dockerfile.api` and
  `scripts/dev.py` pass `--no-access-log` to `uvicorn`, because the ASGI
  request middleware (§3.3) emits the structured HTTP completion line.
- **Native worker process configuration:** Native workers run as host processes
  supervised by the host launcher (`deploy/argus`, per
  [native worker](native-worker.spec.md)), not containers launched by the API;
  they read `ARGUS_LOG_LEVEL` and `ARGUS_LOG_FORMAT` directly from the host
  environment or `$ARGUS_HOME/worker.env`.
- **Third-party noise floor:** `httpx2`, `aiosqlite`, `urllib3`, and
  `watchfiles` are clamped to `WARNING` unless `ARGUS_LOG_LEVEL=DEBUG`.
  `httpcore2` emits only `DEBUG` records (already filtered by root `INFO`), and
  credentialed HTTP suppression (`apps/api/src/argus_api/integrations/checks.py`)
  stays active even at `DEBUG`.
- **Single-line guarantee:** In `json` mode every record (including tracebacks
  in the `exc` field) is strictly one line. In `text` mode message newlines are
  escaped (`\n`) while tracebacks print below the record for readability.

## 3.2 Record shape and `contextvars` propagation

Every log record carries a fixed-width UTC ISO-8601 timestamp with millisecond
precision (`YYYY-MM-DDTHH:MM:SS.mmmZ`, shorter than the microsecond strings
stored in SQLite by `apps/api/src/argus_api/db/database.py`).

A `log_context(**fields)` context manager binds correlation fields into a
`ContextVar[dict[str, str | int]]`, merged on entry and restored via token on
exit (safe across concurrent `asyncio` tasks).

Canonical context keys (any key set to `None` is omitted):

| Key | Meaning |
| --- | --- |
| `req_id` | Request correlation ID (`X-Request-ID`) |
| `task_id` | Task UUID |
| `attempt` | Attempt number (integer) |
| `agent_id` | Agent UUID |
| `instance_id` | Worker instance identifier |
| `lease_id` | Account lease UUID |
| `pool` | Pool name |
| `account_id` | Provider account UUID |
| `provider` | Provider name (`claude`, `codex`, `cursor`, `copilot`, `google`, `muse`, `custom`, `local`) |
| `loop` | Supervised background loop name |
| `tool` | MCP tool name |

Format examples:

- `text`:
  `2026-12-09T16:50:11.123Z INFO argus_api.tasks.service req_id=7f3a9c12ab04 task_id=t-123 attempt=2 agent_id=a-456 | task claimed`
- `json`:
  `{"ts":"2026-12-09T16:50:11.123Z","level":"INFO","logger":"argus_api.tasks.service","req_id":"7f3a9c12ab04","task_id":"t-123","attempt":2,"agent_id":"a-456","msg":"task claimed"}`

Additional per-record structured fields (such as `phase`, `status`, `code`,
`duration_ms`, `wait_ms`, `hold_ms`, `outcome`) may be passed via
`extra={"fields": {...}}` or through `log_span`; they render in the same
`key=value` segment (in `text`) or top-level object (in `json`).

## 3.3 Request correlation (`X-Request-ID`) across API, MCP, and Worker

- **API ASGI middleware:** An outermost pure-ASGI middleware in `apps/api` (no
  `BaseHTTPMiddleware`, so SSE and streaming responses are never buffered) runs
  on every HTTP request:
  1. Checks whether `req_id` is already bound in `log_context` (an in-process
     ASGI subrequest such as an MCP tool calling REST via `ASGITransport`).
     If so, it reuses that `req_id` and marks the hop as an internal subrequest.
  2. Otherwise, reads incoming `X-Request-ID` if it matches
     `^[A-Za-z0-9._-]{1,64}$`; if missing or invalid, mints a 12-hex-character
     random ID (`secrets.token_hex(6)`), and binds `req_id` in `log_context`.
  3. Attaches `X-Request-ID` to every HTTP response header (including `204`,
     `4xx`, `5xx`, and `/mcp`).
  4. Emits one completion record with `method`, `path` (path only, never the
     query string), `status`, `duration_ms`, and caller kind (`admin`, `agent`,
     `orchestrator`, `anonymous`) when known.
- **Access-log verbosity (avoiding poll floods):**
  - `5xx` logs at `ERROR`; `401`, `403`, `429` log at `WARNING`; other `4xx`
    log at `INFO`.
  - Successful (`2xx`/`3xx`) state-changing requests (`POST`, `PUT`, `PATCH`,
    `DELETE`) log at `INFO`, **except** high-frequency worker polling and
    in-process ASGI subrequests:
    - `POST /api/tasks/claim` returning `204` → `DEBUG`
    - `POST /api/agents/{id}/heartbeat` returning `200` → `DEBUG`
    - Internal ASGI subrequests (already-bound `req_id`) → `DEBUG`
  - Successful `GET`/`HEAD` requests — including `/healthz`, `/readyz`,
    `/api/metrics`, dashboard reads, and `/api/events` SSE — log at `DEBUG`
    (non-`2xx`/`3xx` still log at `INFO`/`WARNING`/`ERROR` as above).
  - **Long-lived streams (`/api/events`, streaming `/mcp`):** `duration_ms` is
    total connection lifetime from request entry until the final
    `http.response.body` (`more_body=False`) or client disconnect. Because
    `GET /api/events` `200` logs at `DEBUG`, a long-lived SSE stream is not
    mistaken for a slow request.
- **MCP tool calls (`apps/api/src/argus_api/mcp_tools/_core.py`):**
  There is no single MCP dispatcher; `tool()` registers each tool function and
  each tool calls REST through `_call()`. Wrapping `fn` inside `tool()`'s
  `register` (with `functools.wraps` so the MCP SDK sees the original parameter
  annotations and schema) binds `log_context(tool=fn.__name__, task_id=...)`
  (when a string `task_id` argument is present) and logs one completion line
  (`tool`, `outcome` = `ok` | `error` | `cancelled`, `duration_ms`; `task_id`
  is found whether passed by keyword or position). `_call()` forwards the
  bound `req_id` as `X-Request-ID` on its `httpx.ASGITransport` request, and
  the middleware's reuse rule above keeps one `req_id` and suppresses duplicate
  `INFO` access lines for the inner `/api/...` hop. Tool arguments and return
  payloads are never logged.
- **Worker HTTP client (`apps/worker/src/argus_worker/api_client.py`):**
  `ArgusClient._call()` mints a fresh `X-Request-ID` (`secrets.token_hex(6)`)
  for **every** outbound HTTP attempt (retries do **not** reuse the same
  `X-Request-ID`, so each attempt is distinct in API logs while correlated by
  the worker's bound `task_id` and `attempt`). `ArgusClient._call()` attaches
  the sent ID to `ArgusError.request_id` directly (it does not depend on an
  echoed header, so transport errors and truncated responses still carry the
  ID).

## 3.4 Control-plane, proxy, and database instrumentation

- **HTTP error handlers (`apps/api/src/argus_api/main.py`):**
  `domain_error`, `invalid_transition`, and `request_invalid` log one structured
  record (`status`, `code`, `method`, `path`, plus any bound context) at `INFO`
  for routine client/state conflicts (`404`, `409`, `422`) and `WARNING` for
  auth, permission, throttle, or server errors (`401`, `403`, `429`, `5xx`).
  Request bodies and validation `input` values are never logged.
- **Claim and routing diagnostics (`apps/api/src/argus_api/tasks/claim.py`):**
  - A `disk_low` refusal raises `ConflictError(code="disk_low")` (HTTP `409`)
    and is already recorded by the error handler above, not as a `204`.
  - A successful claim logs `INFO` with `task_id`, `attempt`, and `agent_id`,
    emitted after the transaction commits (`Tx.after_commit`), so a rollback
    never leaves a false line.
  - When `claim()` returns `None` (`204`), it adds **zero extra database
    queries** inside the write transaction. It reports only the facts already
    known on that path:
    1. `reason=stale_host` when `_on_stale_host()` returned true (`DEBUG`, plus
       a rate-limited `INFO` at most once per 60 s per `agent_id` and reason).
    2. `reason=no_match` when the candidate query returned no rows (`DEBUG`
       only; capability mismatches against live workers are already persisted
       and logged when `_note_incompatible()` writes a `task.incompatible`
       event).
    3. `reason=candidates_skipped` when the candidate query returned one or more
       rows but every candidate was skipped in-loop, carrying the already-known
       in-loop counts (`quota_wait`, `budget_exhausted`, `runtime_gate`,
       `execution_chain`, `no_account`): logged at `DEBUG`, plus a rate-limited
       `INFO` summary at most once per 60 s per `agent_id` and reason.
- **Credential proxy (`apps/api/src/argus_api/proxy/server.py`):**
  `ProxyStats.observe()` logs every `Observation` with structured fields
  (`lease_id`, `provider`, `mode`, `upstream_host`, `status_code`,
  `latency_ms`, `from_upstream`, and when set `proxy_error_code` and
  `exception_type` for proxy-generated `502`s). Proxy-generated upstream
  failures use the message `credential proxy upstream failure`; other requests
  use `credential proxy request`. Emit at `WARNING` when
  `not obs.from_upstream` or `obs.status_code >= 400`, and `INFO` otherwise.
  Headers (including `Proxy-Authorization` values), query strings, bodies, TLS
  session details, and exception messages remain strictly excluded.
- **CONNECT Mode B (`apps/api/src/argus_api/proxy/connect.py`):** Observations
  for `CONNECT` add `peer_addr`, `peer_port`, and `proxy_auth_present` (boolean
  presence of `Proxy-Authorization`, not its value). `lease_id` and `provider`
  are `-` until CONNECT proxy credentials verify and active grants load; after
  that they identify the lease used for logging on that tunnel (same values as
  metrics). These fields do not change anything on the wire.
- **CONNECT TLS handshake failure (`495`):** When the client does not complete
  TLS with the proxy leaf after `200 Connection Established`, the proxy records
  `status_code=495` with `from_upstream=false` only in structured logs and
  metrics — not as an HTTP status on the tunnel. The log includes
  `tls_error_type`: the exception class name, or `Class:REASON` when
  `ssl.SSLError.reason` is a short uppercase token; never the exception message.
  Message remains `credential proxy request` at `WARNING`. Correlate missing CA
  trust using `peer_*`, `proxy_auth_present`, and authenticated `lease_id` /
  `provider` (when not `-`).
- **Supervised background loops (`apps/api/src/argus_api/main.py`):**
  `asyncio.create_task()` copies the caller's `contextvars` at task creation
  time, so binding `loop` inside `supervise_task()` (which receives an already
  created `Task`) would never reach the loop coroutine. Instead, `start_loop`
  in `main.py` takes the loop `name` and binds `log_context(loop=name)` around
  `asyncio.create_task(coro)` so the task inherits `loop=<name>` for its entire
  lifetime.
- **SQLite writer contention (`apps/api/src/argus_api/db/database.py`):**
  `Database.write()` reuses its existing `self._write_since` monotonic stamp
  (recorded immediately after acquiring `self._write_lock`, before
  `BEGIN IMMEDIATE`, and cleared in `finally`, matching `write_held_for()`):
  - `wait_ms`: time spent waiting to acquire `self._write_lock`.
  - `hold_ms`: time from `self._write_since` until exiting the lock block
    (covering `BEGIN IMMEDIATE`, transaction body, and `COMMIT`/`ROLLBACK`).
  - When `wait_ms >= 250` or `hold_ms >= 250` (a fixed `_SLOW_WRITE_MS = 250`
    constant, no extra env setting), log a `WARNING` carrying `wait_ms`,
    `hold_ms`, and the active `log_context` (`req_id`, `loop`, `task_id`). SQL
    statements and bound parameter values are never logged. The warning is
    emitted after the writer lock is released, so logging cannot extend the hold.

## 3.5 Worker attempt lifecycle spans

`apps/worker` binds `agent_id` and `instance_id` for the worker's lifetime and
enters `log_context(task_id=task.id, attempt=task.attempt)` from claim receipt
until `after_attempt` completes.

A small helper `log_span(logger, phase, **fields)` (sync and async context
managers in `argus_core.logging`) emits a start record at `DEBUG` and a
completion record at `INFO` (or `WARNING` on `refused`/`lost`/`error`) with
`phase`, `outcome` (`ok` | `refused` | `lost` | `error` | `cancelled`), and
`duration_ms`.

The heartbeat loop binds the current attempt's `task_id` and `attempt` on each
beat, so its failures correlate too. A `report` span covers one report including
its transient retries (it warns only when the report finally fails) and the
fail delivery paths.

The native worker instruments one span per attempt phase:

1. `claim` — not a span (the claim is a long poll): one `INFO` `task claimed`
   record when the attempt context is established.
2. `leases` — engine/executor leases acquired and proxy settings resolved.
3. `preflight` — workspace checkout/restore, inputs, integrations, and
   repository/executor preflight checks.
4. `container_start` — session container created and started.
5. `session_turn` — each engine turn (initial or resumed after steer/pause),
   carrying the lease's `provider`.
6. `report` — attempt result (`complete`, `fail`, `block`, `pause`) delivered
   to the API.
7. `checkpoint` and `teardown` — unpublished work preserved and container
   stopped/removed.

Every relay module in `apps/worker/src/argus_worker/relays/` — background tasks
(`attach`, `changes`, `command_blocked`, `milestones`, `provisional_usage`,
`task_signals`, `usage`) and synchronous attempt helpers (`fenced`, `pr_urls`,
`stderr_tail`) — runs within or is spawned inside the attempt's `log_context`,
so relay warnings always carry `task_id` and `attempt`.

## 3.6 Secret redaction and log safety

Operational logs are treated as readable by operators and third-party log
shippers, so secrets must never appear in them:

- **Redaction happens inside the formatters, never in a `logging.Filter`:**
  A `logging.Filter` runs before formatting and cannot see formatted exception
  tracebacks or rendered structured fields. Both `TextFormatter` and
  `JsonFormatter` in `argus_core.logging` apply `argus_core.redact.redact()`
  (with registered process secrets) to:
  1. The rendered message (`record.getMessage()`).
  2. Formatted exception text (`formatException(...)`) and stack info.
  3. Every string value in `log_context` and `extra["fields"]`.
  In `JsonFormatter`, redaction runs on each string **before** `json.dumps()`
  so JSON escaping (e.g., `\"token\"`) cannot prevent `redact()`'s patterns
  from matching.
- **Process secret registry:** Callers register known process secrets (such as
  the worker's bootstrap/agent bearer tokens and active CONNECT proxy
  passwords) via `register_redacted_secret(value)` /
  `unregister_redacted_secret(value)`. The registry is bounded and thread-safe.
- **Allowlisted structured values:** Structured context fields and
  `extra["fields"]` hold only short scalar identifiers, counts, durations,
  status codes, and reason codes. Raw prompts, task specs, diffs, tool
  arguments, HTTP headers, query strings, and credential blobs are prohibited
  in operational logs.
- **Credentialed HTTP trace suppression:** The context-local `logging.Filter`
  in `apps/api/src/argus_api/integrations/checks.py` stays in place to suppress
  `httpx2`/`httpcore2` trace records during credentialed outbound probes.

## 3.7 Phased delivery

- **Phase 1 (Foundation):** `argus_core.logging` (`configure_logging`,
  `TextFormatter` / `JsonFormatter` with built-in redaction, `log_context`,
  `log_span`, secret registry), startup wiring in `apps/api`, `apps/worker`,
  `deploy/Dockerfile.api`, and `scripts/dev.py` (`--no-access-log`), pure-ASGI
  `X-Request-ID` middleware, `ArgusClient` per-attempt `X-Request-ID` and
  `ArgusError.request_id`, and `ProxyStats.observe()` structured/level update.
- **Phase 2 (Blind spots):** API error handlers, zero-extra-query `claim()`
  diagnostics, MCP `tool()` wrapper + `_call()` `X-Request-ID` forwarding,
  `start_loop` context binding, `Database.write()` slow-write warnings (250 ms
  constant), and native worker attempt lifecycle spans + relay context
  inheritance.

# 4. Open Questions

1. **Explicit DB write labels:** Is `req_id` + `loop` + `tool` context enough
   to identify slow SQLite writes in practice, or should hot transactions also
   pass an explicit `label` to `Database.write(label=...)`?
2. **Phase 3 diagnostics:** Only after Phases 1–2 run on the preview node,
   decide whether a read-only CLI/API "attempt timeline" stitcher or opt-in
   OTLP export is still needed.

# 5. Constraints

- **Single-node, zero new runtime dependencies:** Python stdlib only (`logging`,
  `contextvars`, `json`, `secrets`, `time`, `datetime`, `functools`) plus
  existing `argus_core.redact`. No external services, sidecars, or third-party
  logging packages.
- **Direct `stderr` writes (accepted single-node trade-off):** Handlers write
  synchronously to `stderr` rather than buffering through a background queue,
  so crash/OOM diagnostics are not lost on abrupt exit and no extra shutdown
  thread is required. On a stalled container log-driver pipe a write can block
  the event loop; if pipe backpressure ever appears in practice, stdlib
  `logging.handlers.QueueHandler` + `QueueListener` is the drop-in upgrade.
  Logging never writes to SQLite, never acquires `Database.write()`, and never
  performs network I/O.
- **No SSE or streaming buffering:** Request correlation middleware must be a
  pure ASGI middleware, never Starlette's `BaseHTTPMiddleware`, so `/api/events`
  SSE streams and chunked responses are unaffected.
- **Bounded memory:** `contextvars` state is per-task and reset on exit; the
  exact-secret redaction registry and claim-miss rate-limit table are bounded so
  long-lived processes cannot leak memory.
- **Secret-safe by construction:** No credential, bearer token, `Authorization`
  header, query string, or request/response body may appear in operational logs
  at any level, including `DEBUG` and exception tracebacks.
- **Test hygiene:** Logging tests must not rely on sleeps, wall-clock asserts,
  or leaking global logging state (`configure_logging` must be safe to call in
  tests and cleanly restorable).

# 6. Implementation Consequences

- **New module:** `packages/core/src/argus_core/logging.py` (`configure_logging`,
  `TextFormatter`, `JsonFormatter`, `log_context`, `log_span`,
  `register_redacted_secret`, `unregister_redacted_secret`).
- **API wiring:**
  - `apps/api/src/argus_api/config.py`: `log_level` and `log_format` settings
    validated in `Settings.from_env()`.
  - `apps/api/src/argus_api/main.py`: call `configure_logging()` on startup,
    mount the pure-ASGI `RequestLoggingMiddleware`, bind `loop=<name>` inside
    `start_loop` before `asyncio.create_task()`, and log structured records in
    `domain_error`, `invalid_transition`, and `request_invalid`.
  - `apps/api/src/argus_api/db/database.py`: reuse `_write_since` to compute
    `wait_ms` and `hold_ms` in `Database.write()` and warn at `_SLOW_WRITE_MS`
    (`250`).
  - `apps/api/src/argus_api/proxy/server.py`: update `ProxyStats.observe()` to
    emit structured fields and log `WARNING` on `4xx`/`5xx` or proxy refusals.
  - `apps/api/src/argus_api/mcp_tools/_core.py`: wrap registered tool functions
    inside `tool()`'s `register` (`functools.wraps`) to bind `tool` / `task_id`
    and time calls, and forward bound `req_id` as `X-Request-ID` in `_call()`.
  - `apps/api/src/argus_api/tasks/claim.py`: log claim success and zero-query
    `stale_host` / `no_match` / `candidates_skipped` diagnostics.
  - `deploy/Dockerfile.api` and `scripts/dev.py`: pass `--no-access-log` to
    `uvicorn`.
- **Worker wiring:**
  - `apps/worker/src/argus_worker/config.py` and `cli.py`: validate
    `ARGUS_LOG_LEVEL` / `ARGUS_LOG_FORMAT`, call `configure_logging()`, and
    register bootstrap/agent tokens with the redaction registry.
  - `apps/worker/src/argus_worker/api_client.py`: mint a fresh `X-Request-ID`
    per HTTP attempt and attach it to `ArgusError.request_id`.
  - `apps/worker/src/argus_worker/loop.py` and `hooks.py`: bind `agent_id`,
    `instance_id`, `task_id`, `attempt`, wrap attempt phases with `log_span`,
    and ensure all relays (`attach`, `changes`, `command_blocked`, `fenced`,
    `milestones`, `pr_urls`, `provisional_usage`, `stderr_tail`,
    `task_signals`, `usage`) execute within that context.
- **Docs:** this spec is cross-linked from [operations](operations.spec.md).

## Verification boundary

- Commands:
  - `uv run pytest -q packages/core/tests/test_logging.py`
  - `uv run pytest -q apps/api/tests/test_logging.py`
  - `uv run pytest -q apps/worker/tests/test_logging.py`
  - `make check`
- Verified (Phase 1, unit and fixture level):
  - `argus_core.logging`: `ARGUS_LOG_LEVEL` / `ARGUS_LOG_FORMAT` parsing and
    validation, UTC millisecond timestamps, `text` single-line escaping and
    `json` single-line encoding (including tracebacks), `contextvars` isolation
    across concurrent `asyncio` tasks, formatter-level redaction (regex, exact
    ref-counted secret registry, tracebacks, and pre-JSON redaction),
    `configure_logging` uvicorn/third-party wiring and `LogCaptureHandler`
    preservation, and `log_span` outcomes/durations.
  - `apps/api`: `Settings.from_env()` log validation, `RequestLoggingMiddleware`
    (`X-Request-ID` validation/mint/echo, internal subrequest reuse and `DEBUG`
    demotion, poll-flood `DEBUG` filtering, query-string exclusion, and
    non-buffering streaming), and `ProxyStats.observe()` structured fields and
    `INFO`/`WARNING` split.
  - `apps/worker`: `WorkerSettings.from_env()` log validation, `ArgusClient`
    per-attempt `X-Request-ID` minting, `ArgusError.request_id`, token
    redaction registration/unregistration, and `cli.main()` `-v` override.
- Verified (Phase 2, unit and fixture level):
  - `apps/api`: MCP `tool()` wrapper (`tool`/`task_id` binding, `ok`/`error`
    outcome, no argument logging, SDK signature preserved) and one `req_id`
    shared between an `/mcp` call and its in-process REST hop; error handler
    levels and fields without request input; `Database.write()` slow-write
    warning carrying only `wait_ms`/`hold_ms`; claim success and the
    `no_match` / `candidates_skipped` reasons with the 60 s per-agent `INFO`
    rate limit.
  - `apps/worker`: attempt spans (`leases`, `container_start`, `session_turn`,
    `report`, `teardown`) in order, each carrying `agent_id`, `instance_id`,
    `task_id` and `attempt`.
- Not verified:
  - Real-container smoke of `deploy/Dockerfile.api` verifying `argus_api` `INFO`
    records (including `ProxyStats.observe()`) appear in `docker logs` with UTC
    timestamps and without duplicate uvicorn access lines.
