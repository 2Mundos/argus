---
status: implemented
created: 2026-12-16
updated: 2026-12-24
---

# Host Worker Supervisor and Multi-Worker Scaling

# 1. Purpose and Scope

With NanoClaw retired ([native worker](native-worker.spec.md)), `argus-worker` is the
primary coding-worker runtime. Previously, `deploy/argus` started a single standalone
`argus-worker` process outside any pool instance (`instance_id: null`), registered the
`native` pool at `desired_replicas: 0`, and refused every API, MCP, and dashboard
launch or scale-up with `409 worker_launch_host_only`.

This spec defines:

- A **host-side worker supervisor** (`argus-worker supervisor` in `apps/worker/`) run on
  the Docker host by `deploy/argus`, supervising `0..N` host `argus-worker` child
  processes against the `native` pool's `desired_replicas` and `instances` rows without
  ever mounting `/var/run/docker.sock` inside the Argus API container.
- **Host-managed pool instances** in the API (`POST /api/pools/{name}/supervisor/sync`,
  SQLite table `host_supervisors`), so native workers belong to the `native` pool,
  receive managed `instances` rows, display names, live status, logs, drain, recycle,
  and termination across Pools, Agents, Fleet Health, REST, and MCP.
- **Multi-worker launcher controls** in `deploy/argus`:
  `argus worker setup [--count N] [-y]`, `argus worker scale <N> [--force]`,
  `argus worker logs [slot|supervisor] [-f]`, and multi-slot `status` / `up` / `update`
  / `restore` / `down` / `remove`.
- **Dashboard & MCP scaling** for supervised `worker` pools: working `+`/`-` scale
  controls, **Create worker** (`POST /api/pools/{name}/launch`), **Terminate**,
  **Logs**, and **Drain** when the host supervisor is alive, failing closed when it is
  offline.

# 2. Non-Goals

- **No Docker socket in the Argus API container for native workers.** The API container
  never starts or stops host processes or task containers; only the host supervisor
  does.
- **No extra external service or separate binary.** The supervisor is a subcommand
  (`argus-worker supervisor`) of the existing `apps/worker` Python package in
  `$ARGUS_HOME/worker-venv`, keeping the install strictly
  [single-node](single-node.spec.md).
- **No remote host supervisors yet.** Native workers remain same-host with the Argus
  Credential Proxy ([credential proxy](credential-proxy.spec.md) §3.6).
- **No auto-installing the host venv from the API.** `POST /api/fleet/workers`
  (`create_worker`) for the `native-worker` template stays refused with
  `409 worker_launch_host_only` when creating a new `worker` pool from scratch: initial
  host setup still runs `argus worker setup` on the host.

# 3. Decisions Made

## 3.1 Host Supervisor Liveness (`host_supervisors`)

Migration `0109_host_supervisors.sql` adds:

```sql
CREATE TABLE host_supervisors (
    pool              TEXT PRIMARY KEY REFERENCES pools (name) ON DELETE CASCADE,
    node_id           TEXT NOT NULL,
    pid               INTEGER,
    version           TEXT,
    last_heartbeat_at TEXT NOT NULL
) STRICT;
```

- A host supervisor is **alive** when `tx.now - last_heartbeat_at <= 30 s`
  (`SUPERVISOR_STALE_AFTER`).
- `Pool` exposes an additive `supervisor_alive: bool | None = None` field (`True`/`False`
  for `RuntimeKind.WORKER` pools, `None` for other runtimes).
- The API reconciler never calls Docker for `RuntimeKind.WORKER` pools. When a `worker`
  pool has `desired_replicas > 0` or live instances and its supervisor is missing or
  stale, the reconciler marks the pool `unreachable` with a clear message naming
  `argus worker setup`.

## 3.2 Reconciliation Sync Protocol (`POST /api/pools/{name}/supervisor/sync`)

Endpoint called with the pool's supervisor token (3.6) by `argus-worker supervisor` on startup, on every
poll tick (default `2 s`), immediately on child exit, and immediately on `SIGUSR2`
(sent by `argus worker scale`).

1. **Observe:** The supervisor reports `{node_id, pid, version, children}` where each
   child carries `{instance_id, slot, state: "starting" | "running" | "exited", pid?,
   exit_reason?, log_tail?}`. `log_tail` is sent only when the child's log file changed since the
   previous sync, bounded to the last 100 lines / 16 KiB and scrubbed of proxy secrets.
2. **Decide (one `Database.write()` transaction using `tx.now`):**
   - Refuse with `409` if the pool is not `RuntimeKind.WORKER`.
   - Upsert `host_supervisors` with `last_heartbeat_at = tx.now`.
   - Promote reported `"running"` `reserved` instances to `"running"`
     (`running_at = tx.now`, `agent_image = pool.worker.agent_image`).
   - Leave a reported `"starting"` instance `reserved`: the supervisor holds its start
     back (3.5), so it is neither lost nor replaced. Reserved instances of `worker` pools
     do not use the reconciler's budget of Docker starts in flight.
   - Confirm reported `"exited"` instances—and any non-terminated instance of the pool
     missing from `children`—via `finish_termination` (ending agents, revoking tokens,
     releasing held tasks if still claimed, marking `terminated`, recording
     `instance.terminated`).
   - Emit `StopCommand(mode="terminate")` for every live instance in state
     `"terminating"`.
   - Emit `StopCommand(mode="drain")` for every live `"running"` instance with
     `draining = 1`.
   - Compute `desired = min(pool.desired_replicas, pool.max_replicas)` against active
     (non-draining, non-terminating) live instances:
     - **Scale up (`alive < desired`):** Pick the lowest free slot (`native` for slot 1
       so existing workspaces are preserved; `native-2`, `native-3`, ... for slots
       `>= 2`), pick a free worker display name (`suggest(taken)`), insert an
       `instances` row (`provider_ref = "host:<slot>"`, `state = "reserved"`,
       `agent_name`, `image`, `agent_image`), mint a one-time `worker` bootstrap token
       bound to `instance_id`, and emit `StartCommand`.
     - **Scale down (`alive > desired`):** Mark `excess` active instances as
       `draining = 1`—preferring idle instances first and highest slot numbers first so
       slot 1 (`native`) stays alive longest—drain their active agents, and emit
       `StopCommand(mode="drain")`.
   - Set pool `status = "ok"`, `last_error = None`.
3. **Act (outside the write transaction):**
   - Store any received `log_tail` in the API's bounded in-memory `HostLogStore` (evicted
     on termination) and notify `on_terminated` workspace cleanup for confirmed
     terminations.
   - On the host, the supervisor spawns a child `argus-worker` for each `StartCommand`
     (stripping `ARGUS_SUPERVISOR_TOKEN` from the child environment; passing only the
     one-time `ARGUS_BOOTSTRAP_TOKEN`, `ARGUS_WORKER_NAME`, `ARGUS_WORKER_INSTANCE`,
     workspace/checkpoint/recovery dirs, `ARGUS_AGENT_IMAGE`, and resource/seccomp
     settings).
   - For `StopCommand(mode="drain")`, the supervisor sends `SIGUSR1` once so the child
     finishes any active task, calls `/api/agents/leave`, and exits cleanly.
   - For `StopCommand(mode="terminate")`, the supervisor sends `SIGTERM` and escalates
     to `SIGKILL` after `stop_grace_s`, per child and without blocking the next sync.
   - On supervisor `SIGTERM`/`SIGINT`, it forwards `SIGTERM` to all live children,
     waits up to `stop_grace_s`, and sends one final `sync` reporting them `"exited"`.

## 3.3 Scale, Launch, Terminate, and Logs across Surfaces

- **Scale (`POST /api/pools/{name}/scale`, MCP `scale_pool`, Dashboard `+`/`-`, CLI
  `argus worker scale <N> [--force]`):**
  - Scaling a `worker` pool is allowed (`0..N`, same cap and orchestrator policy
    decision rules as other pools).
  - `ScaleRequest` gains optional `force: bool = False` (admin-only; non-admin gets
    `403`). When `force=True` scales down a `worker` pool, excess instances are
    immediately marked `terminating` (`request_termination`, requeuing held tasks) so
    the supervisor sends `SIGTERM` instead of `SIGUSR1` drain.
- **Launch (`POST /api/pools/{name}/launch`, MCP `launch_worker`, Dashboard
  Create worker):**
  - Allowed on an existing `worker` pool when `discover_pool` verifies the host
    supervisor is alive (`host_supervisor` check `ok: True`) and all other checks pass;
    otherwise fails closed with `409 not_launchable` naming `argus worker setup`.
- **Pool upsert (`PUT /api/pools/{name}`):**
  - Allowed with `desired_replicas >= 0` for `worker` pools so `argus worker setup` can
    set the initial count while preserving an existing pool's `desired_replicas` on
    restart/update.
- **Instance logs (`GET /api/instances/{instance_id}/logs`):**
  - For `worker` pools, reads the bounded tail from `HostLogStore` (200 OK, empty when
    no lines arrived yet) instead of calling `docker logs` on `host:<slot>`.
  - While an agent holds a task, `AgentDetail` continues to show the task live log;
    when idle, `LogTail` shows the host worker's supervisor output.
- **Dashboard (`Pools.tsx`, `Agents.tsx`, `GuidedWorker.tsx`):**
  - `Pools` shows live `+`/`-` scale controls (`live_instances / desired_replicas`,
    `max N`) and the live instances table (state, agents, since, Logs, Terminate) for
    `worker` pools, with an offline note when `supervisor_alive` is `false`.
  - `Agents` **Create worker** works directly on `native` when the supervisor is alive.

## 3.4 Launcher Commands (`deploy/argus`)

- `argus worker setup [--count N] [-y]`: configures native workers (`ARGUS_WORKER_COUNT`,
  default `1`, or preserves existing `native` pool `desired_replicas` if re-run without
  `--count`), provisions the `native` pool (`max_replicas = max(N, existing_max, 4)`),
  writes `$ARGUS_HOME/worker-supervisor.env` (mode `0600`), and starts
  `argus-worker supervisor` (`worker-supervisor.pid` / `worker-supervisor.log`). Stops
  any legacy single-worker `worker.pid` cleanly on upgrade.
- `argus worker scale <N> [--force]`: validates `N >= 0`, ensures the supervisor is
  running when `N > 0`, calls `POST /api/pools/native/scale` (with `force`), persists
  `ARGUS_WORKER_COUNT=N` in `argus.env`, and sends `SIGUSR2` to the supervisor for
  immediate reconciliation.
- `argus worker logs [slot|supervisor] [-f]`: tails `$ARGUS_HOME/workers/<slot>.log`
  (accepting `1`/`native`, `2`/`native-2`, ..., default `1`) or
  `$ARGUS_HOME/worker-supervisor.log` (`supervisor`).
- `argus worker status`: prints supervisor PID/state, configured count, and every active
  slot from `$ARGUS_HOME/workers/state.json`.
- `argus up` / `update` / `restore` / `down` / `worker remove [--purge]`: cleanly stop
  and restart the supervisor across upgrades and remove all supervisor/worker state on
  `--purge`.

## 3.5 Crash-loop Backoff and Orphaned Workers

- **Backoff.** A child that fails on its own (non-zero exit) within 60 s of its start, or
  that cannot be spawned, counts as a crash of its slot. The slot's next start waits 5 s,
  doubling with each crash in a row up to 300 s. The supervisor holds the start command
  and reports the instance as `"starting"`; other slots are not affected. A child that
  exits cleanly or stays up longer clears the count, and so does restarting the
  supervisor. A stop command for a held start ends it without spawning. The cap stays
  under the one-hour life of the bootstrap token in the held command.
- **Orphans.** A supervisor that is killed (the launcher does so 5 s after `SIGTERM`)
  leaves its children running. On startup, before the first sync can hand their slots and
  workspaces to new workers, the supervisor reads the pids in `state.json` and stops the
  ones that are still its workers: `SIGTERM`, then `SIGKILL` after `stop_grace_s`. A pid
  counts only when `/proc` shows an `argus-worker` command started with the same
  `ARGUS_URL`, node, slot and worker name, and it is signalled through a pidfd, so a
  reused pid is never touched. If the recorded supervisor is still running, nothing is
  reaped. Without `/proc` (not Linux) the workers cannot be verified and are left alone.

## 3.6 Supervisor Token

The supervisor authenticates with its own token (`argus_sup_…`, scope `supervisor`), not
with the host's admin token. The one exception is an older release (see Launcher below).

- **What it opens.** `POST /api/pools/{name}/supervisor/sync` of the pool it was made for. Any
  other pool's sync and every other route answer `403`, whatever scope the route asks for,
  and MCP lists no tool for it. That is one check in `deps.get_caller`, so a new route is
  closed to it by default. An admin token still works on the sync.
- **What it can still do.** A sync answer carries bootstrap tokens for the pool's workers, so
  its holder can register as a worker of that pool. It cannot scale, read tasks or accounts
  as itself, or mint other tokens.
- **Life.** `POST /api/pools/{name}/supervisor/token` (admin) mints it and revokes the one
  before; the secret appears only in that answer. `DELETE` on the same path revokes it. It
  goes with its pool, and never counts as a live admin token. There is no MCP tool, as for
  admin tokens.
- **Launcher.** Every supervisor start mints a fresh one into `worker-supervisor.env` (mode
  600), and `argus worker remove` revokes it. A release without the endpoint (`404` or `405`)
  gets the admin token as before; any other failure stops the start. An install changes over
  at its next worker start, with no step for the operator.
- **Events** of a sync name `supervisor:<pool>` as their actor.

# 4. Open Questions

- **Remote host supervisors:** deferred until the Credential Proxy supports remote
  workers ([credential proxy](credential-proxy.spec.md) §3.6).

# 5. Constraints

- **[Single node](single-node.spec.md):** Zero external services; supervisor runs inside
  the existing `argus-worker` virtualenv on the host.
- **Credential isolation:** `ARGUS_SUPERVISOR_TOKEN` is stripped before spawning child
  `argus-worker` processes; children receive only a one-time `worker` bootstrap token
  bound to their `instance_id`, and task containers never receive any Argus agent or
  supervisor token.
- **Database writes:** `sync` performs all state transitions in one `Database.write()`
  transaction using `tx.now` with zero network or subprocess calls inside the
  transaction.

# 6. Implementation Consequences

- **Migrations:** `0109_host_supervisors.sql` and `0112_supervisor_tokens.sql` in
  `apps/api/src/argus_api/db/migrations/`.
- **Core:** `packages/core/src/argus_core/fleet.py` (`ScaleRequest.force`,
  `Pool.supervisor_alive`, `HostChildReport`, `HostSupervisorSyncRequest`,
  `HostWorkerStart`, `HostWorkerStop`, `HostSupervisorSyncResponse`).
- **API:** `apps/api/src/argus_api/fleet/{host_supervisor.py,routes.py,service.py,capabilities.py,reconciler.py}`,
  `apps/api/src/argus_api/main.py`, `apps/api/src/argus_api/mcp_tools/fleet.py`.
- **Worker:** `apps/worker/src/argus_worker/{supervisor.py,cli.py}`.
- **Launcher:** `deploy/argus` and `scripts/test_launcher.py`.
- **Dashboard & OpenAPI:** `apps/dashboard/src/views/{Pools.tsx,GuidedWorker.tsx}`,
  `apps/dashboard/src/catalogFixture.ts`, `packages/api-client/`.
- **Updated specs:** [native-worker.spec.md](native-worker.spec.md),
  [worker-launch.spec.md](worker-launch.spec.md), [launcher.spec.md](launcher.spec.md).

## Verification boundary

- **Commands:** `uv run pytest -q apps/api/tests/test_native_worker_pool.py apps/api/tests/test_launch.py apps/api/tests/test_templates.py apps/worker/tests/test_supervisor.py scripts/test_launcher.py`, `pnpm --filter @argus/dashboard typecheck && pnpm --filter @argus/dashboard test`, `uv run ruff check && uv run ty check`, `python3 scripts/check_specs.py && python3 scripts/validate_docs.py && python3 scripts/check_paths.py --all`.
- **Verified:** Migration `0109_host_supervisors.sql`, supervisor sync (start/drain/terminate/log tail/exit confirmation), `POST /api/pools/{name}/scale` (`force` admin-only), `POST /api/pools/{name}/launch` (online vs offline fail-closed), `HostSupervisor` process/signal/redaction/secret-stripping unit tests, `deploy/argus` `setup --count`/`scale`/`scale --force`/`logs`/`status`/`remove`, and Dashboard Pools/GuidedWorker/Agents views.
- **Not verified:** Live multi-worker execution with real Docker containers and real provider APIs on a deployed host (operator verification after release/update).
