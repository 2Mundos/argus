---
status: implemented
created: 2026-10-16
updated: 2026-12-16
---

# Worker launch and node capabilities

# 1. Purpose and Scope

Let a human (dashboard) or an orchestrator (MCP) **request one more worker** and
watch it come up, and let Argus report what *this node can actually run*
instead of promising it. Builds on pools, the reconciler, and the runtimes in
[worker lifecycle 3.5 and 3.8](worker-lifecycle.spec.md).

In scope:

- `GET /api/fleet/capabilities`: probes each target the node uses (the default
  local Docker daemon plus every target a pool names) and judges each pool
  against it.
- `POST /api/pools/{name}/launch`: asks for one more instance of a pool.
- MCP tools `get_fleet_capabilities` and `launch_worker`: thin calls to the two
  routes above, as for every other tool (worker lifecycle 3.7).
- Dashboard, Agents view: a **Create worker** panel (pool picker, readiness,
  blockers, launch button) and a **Launches** table that follows each pool's
  instances from `reserved` to `running` or to its error.

Guided onboarding (added): the ordinary way to get a first worker is a
**template**, not the raw pool form. `GET /api/fleet/templates` lists the worker
templates Argus supports, which nodes can run each, and exactly what is missing
where one cannot. `POST /api/fleet/workers` creates the pool from a template and
requests its first workers in one confirmed call, so a fresh install with no
pools is not stranded. The dashboard form (Agents view) and the MCP tools
`list_worker_templates` / `create_worker` use the same two routes.

# 2. Non-Goals

- Replacing the low-level pool API. `PUT /pools/{name}` and the pool editor stay
  for anything a template does not cover (Kubernetes, custom images, remote Docker
  hosts); templates only cover the common path.
- A registry or image catalogue service. Templates are a small explicit list in
  the backend plus labels on images already installed on the node.
- Kubernetes in the guided flow (use the pool editor).
- Launching outside a pool, or any new provisioning path. The reconciler remains
  the only thing that starts containers.
- Raising `max_replicas`. Launch never exceeds the cap; asking for more than the
  cap is `scale_pool`, which opens a human decision for orchestrators.
- Launching orchestrators (they start outside Argus, worker lifecycle 3.6).

# 3. Decisions Made

- **A launch is a desired-state change**, not a spawn: it adds one to
  `desired_replicas` in one write transaction and records `pool.launch_requested`.
  The reconciler reserves the slot and starts the container within one interval.
  The response says *requested*; success is only an instance reaching `running`
  (and later an agent registering). Failures surface on the instance
  (`last_error`, `start_attempts`) and on the pool (`status`, `last_error`).
- **Preflight, no false success.** Before changing anything, launch probes the
  pool's target (outside any write transaction) and refuses with `409
  not_launchable` and the blocking reasons when the pool cannot start an
  instance now. A refused launch changes nothing.
- **Fail closed on a known-broken environment.** A worker started into an
  environment that blocks every task it claims only turns ready tasks into
  blocked ones. So launch also refuses on the environment checks below, and the
  reconciler applies the same checks before each start: a blocking result leaves
  the instance `reserved` with the reasons in `last_error`, marks the pool
  `failing` with them, and starts nothing; the start backoff paces the re-check.
  Only `ok: false` blocks; `ok: null` (not verifiable) never does, and the claim
  keeps its own gates either way. The checks apply to native `worker` pools
  (not system pools):
  - `command_guard`: when the guard is on (the global `command_guard.enabled`,
    or a project override that turns it on) and the pool does not set
    `ARGUS_COMMAND_GUARD=0|off`, the pool's `worker.agent_image`
    `/etc/claude-code/managed-settings.json` must register `command_guard.py` as
    a `PreToolUse` `Bash` hook, read as the claim reads it ([command
    guard](command-guard.spec.md), Missing guard). Missing or malformed is
    `false` (`env_guard_missing`); an image not on the daemon, a target that
    cannot run a throwaway container (Kubernetes), or a failed read is `null`;
    omitted when the guard is off.
  - `project_runtime:<project>`, for each project with `ready` tasks the pool
    can claim (their capabilities within the pool's) and a declared runtime:
    the latest build for the current recipe on the pool's `worker.agent_image`. `ready`
    is `true`; `preparing`, `building` or `verifying` is `false`
    (`runtime_preparing`); `failed`, or a declaration that no longer resolves,
    is `false` (`runtime_failed`). No build, or only builds of an older recipe,
    is `null`: the first claim prepares it ([project
    runtime](project-runtime.spec.md)).
  - `project_repository:<project>`, for each such project with a ready task that
    needs `repository:write`: the claim must name a repository (the project's,
    the URL every pool's allowlist agrees on, else this pool's
    `worker.repositories`); none is `false` (`env_repository_unconfigured`).

  `command_guard` blocks whenever it is `false`. A project check blocks only
  when every project with work the pool can claim has a `false` one: a pool that
  can still serve other projects starts, and the failing project checks stay
  visible in `checks`.
- **Scopes.** `admin` and `orchestrator` may read capabilities and launch;
  `worker` gets `403`. Launch is bounded by `max_replicas` for both (`409
  pool_at_capacity`); unlike `scale`, an admin does not raise the cap implicitly.
- **No duplicate submissions: a launch needs a precondition.** Exactly one of
  these is required:
  - `expected_desired_replicas`: a compare-and-set. The launch applies only if the
    pool's `desired_replicas` still equals it, else `409 stale_pool`.
  - `unconditional: true`: an explicit opt-in to no compare-and-set, always adds
    one. For callers that accept the duplicate risk; a retry of it can add another
    worker.

  Neither is `422 precondition_required`; both is `422 precondition_conflict`.
  Both are refused before the pool is probed or anything is written. The dashboard
  always sends `expected_desired_replicas` and disables the button while a request
  is in flight, so a double click or two tabs create one worker. Orchestrators
  (MCP) must pass it too.
- **Acknowledgment and retries.** `200` means the desired-state write committed
  exactly once. If the response is lost, the caller repeats the same request with
  the same `expected_desired_replicas`: it now gets `409 stale_pool` and creates
  nothing. (It cannot tell its own committed launch from someone else's change by
  the code alone; it reads the pool to see `desired_replicas`.) `desired_replicas`
  is in the database, so this holds across a process restart: a retry after a
  restart sees the committed value.
- **Non-repeatable effects.** Launch itself starts nothing; it only changes
  `desired_replicas`, so repeating it cannot start a container. A container is
  started only by the reconciler, from desired versus existing instances. It
  commits an `instance` row in state `reserved` (with its container name derived
  from the instance id, and a worker display name — see below) before calling
  the target, and one pass sees at most one start per reserved instance. After a
  crash between reserve and start, the next pass observes the pool's containers:
  a `reserved` instance whose container is running is marked `running`, one that
  exited is terminated, and one with no container is started again under the
  same name (a name conflict from the daemon or Kubernetes is treated as
  "already created", not an error). A failed or ambiguous start leaves it
  `reserved` with `last_error` and `start_attempts` visible and is retried with
  backoff. This is reconciliation by deterministic name, not a transactional
  guarantee between the database and the target.
- **Worker display names.** Each reserved instance gets a free single-word
  display name from the same mythology/constellation list the catalog uses for
  pool suggestions (`instances.agent_name`). The reconciler seeds the pick from
  live agent names, other non-terminated instances' assigned names, and pool
  names, so two workers never share a word and a worker is never named after a
  pool. The name is stored on the instance row (stable across start retries) and
  passed as `ARGUS_AGENT_NAME`. Rows that predate the column keep the legacy
  `<pool>-<id[:8]>` form for cleanup matching. Pools are usually one per install;
  the worker name is what operators see on chips and in the rail.
- **Discovery is measured, never configured.** A check is `ok: true`,
  `ok: false`, or `ok: null` (could not be verified, with why); only `false`
  blocks. Docker targets report reachability, engine version, OCI runtimes,
  CPUs and memory; a pool is checked for: public URL set, target reachable,
  `docker.runtime` present on the daemon, requested CPU/memory within the node,
  image (and `worker.agent_image` on `worker` pools) present on the daemon, free
  slot under the cap, the `host_launcher` blocker on `worker` pools, and the
  environment checks above.
  Anything about a remote daemon's filesystem is `null`, not guessed. An image
  that is absent but pullable is `null` ("will be pulled on start"), since a
  registry is not probed.
- Probes time out after 5 s per target and are read-only.
- **Templates are authoritative, small, explicit backend definitions**
  (`fleet/templates.py`), one per supported integration. The retired NanoClaw
  templates (`nanoclaw-socket`, `nanoclaw-sandbox`, `nanoclaw-orchestrator`),
  `Deprecation` notices, `Readiness.host_image` / `Readiness.agent_image`, and
  `Pool.nanoclaw` are removed from the catalog and models; requesting any
  retired template id is rejected with `unknown_template`. The active templates
  are:
  - `argus-worker`: an image that speaks the Argus API (`plain` runtime). Not
    every image qualifies. An image is offered only if it carries the label
    `argus.worker=plain` on the node's daemon (optionally
    `argus.worker.capabilities=a,b`, its capabilities) or is listed by the
    operator in `ARGUS_WORKER_IMAGES` and is present on the node. The reference
    `examples/echo-worker` image carries the label.
  - `native-worker`: Argus's own host-native worker (`worker` runtime, with
    `worker.agent_image` and `worker.workspaces_root`), launched by the host
    launcher only (see below).
- **Nodes.** `local` (this Argus process's Docker) is preselected; other nodes
  are only Docker hosts already configured (`ARGUS_FLEET_DOCKER_HOSTS` or used by
  an existing pool), never a host typed into a request. Each is probed.
- **Readiness is derived, never claimed.** A template is `ready` on a node only
  if every prerequisite is verified true; false *and* unverifiable prerequisites
  both make it not ready and are listed under `missing` with how to fix them.
  Host paths are verified only when the Docker daemon is reached through a local
  unix socket (no `DOCKER_HOST`, or `unix://`) and runs on this filesystem. That
  covers Docker Engine and Docker Desktop for WSL 2. Docker Desktop on macOS
  runs its daemon in a VM with its own paths (the socket sits under `$HOME`), so
  there the checks stay unverifiable. A remote daemon (`tcp://`, `ssh://`,
  `https://`) is unverifiable too, so the guided flow refuses and points at the
  pool editor. (Launching an *existing*, admin-defined pool still treats
  unverifiable checks as non-blocking and shows them as unverified.)
- **Create is server-authoritative.** The request names a template, node,
  **required `name`** (the pool name), quantity (default 1) and, for `argus-worker`, an image chosen
  from the offered ones. The server rebuilds the whole pool from the template and
  the node's facts; the client never supplies image or runtime,
  and an unknown template or image is rejected (`unknown_template`,
  `unknown_image`). Defaults (quantity 1, cap `max(quantity, 3)`, extra
  host `host.docker.internal:host-gateway`, template capabilities) come from the
  catalog and are the same for UI and MCP. **Default capabilities.** Native
  worker pools default to `WORKER_CAPABILITIES` (`repository:write` and
  `task-inputs`), the two things `argus-worker` is built to do, so a new worker
  claims eligible coding tasks with nothing listed. A capability only makes a
  task claimable: the repository lease, preflight, credential scope and
  isolation stay per task. `argus-worker` (`plain`) keeps its image label
  capabilities (or `advanced.capabilities` when supplied). A project's
  repository is not on the pool: the worker resolves it at each claim
  ([knowledge](knowledge.spec.md) 3.1). The catalog also *suggests* a free
  pool name, which the dashboard fills in (editable); the server never picks one
  itself. The suggestion uses the same mythology/constellation word list as
  worker display names (about 170 entries: `atlas`, `nyx`, `lyra`, `orion`,
  ...), the same for every template. It is deterministic for a given set of
  existing pool names (seeded from that set, no clock or RNG state), so
  re-reading the catalog does not reshuffle it, and it changes only once the
  suggested name is taken. It skips names already used by a pool and falls
  back to `<word>-2`, `<word>-3`, ... only when the whole list is taken. The
  list is a static module in `argus_api.fleet`, English only, with no
  dependency, and every entry matches the pool name pattern. Worker names are
  assigned separately at instance reserve (see above); pools are usually one.
- **Selecting or discovering never creates anything.** Only the confirmed POST
  writes: one transaction creates the pool (`desired_replicas` = quantity) and
  records `pool.created`. The name is the idempotency key: it is required (omitting it is `422`), so a
  retry repeats the same name, and a name that exists is `409 pool_exists`. A
  retry or a concurrent duplicate therefore creates no second pool and no extra
  worker. (An auto-picked name would turn every retry into `worker-2`, `worker-3`,
  which is why there is none; no separate key store is needed.) adding a worker
  to an existing pool is `launch`. Refusals (not ready, unknown template, bad
  input) happen before the write and leave no pool. Success still only means
  *requested*; the instance and pool status track the real start.
- **Scopes for provisioning.** `admin`: everything above plus `advanced`
  overrides (capabilities, environment, extra hosts, `max_replicas`). An explicit
  cap must be at least the quantity (`422 invalid_cap`) and at most 1000; unset,
  it is `max(quantity, 3)` and the dashboard shows that default. `orchestrator`: the catalog
  and `create_worker` with template defaults only (`advanced` is `403`), quantity
  within the default cap. `worker`: `403` on both routes.
- **Guided form layout and choice policy** (dashboard):
  - Template choices are one native radio group in a fieldset; each choice is a
    full-width row: radio directly beside the name and status, description below.
  - **Nothing is preselected unless it is both safe and ready**: the first ready
    template without a `warning`. A template with a warning is never preselected,
    and a not-ready template is never the default. With no safe ready option no
    template is chosen, a short prompt says so, and Create is disabled. Selecting
    a not-ready template to read why is allowed; Create stays blocked.
  - The chosen template shows one concise blocking reason; the raw prerequisite
    list, setup instructions and `ARGUS_*` names live in a collapsed "Setup
    details". Any security `warning` and its acceptance checkbox are always
    visible before Create (never inside a disclosure), and the template's notes
    stay visible. Advanced is collapsed initially.
- `docker.extra_networks` lists further existing Docker networks the instance
  container joins in addition to `docker.network`. Entries are non-empty,
  unique and not the primary network. The Docker target resolves every network
  before it creates the container, so an unknown name fails the start with a clear
  error in the instance's `last_error` and creates nothing; it connects each
  network after `containers.run` (or before starting a container left in the
  `created` state), tolerates an already attached network, and removes a container
  it could not connect. Argus never creates or edits a network.
- **Native worker pools are launched by the host launcher only**
  ([native worker](native-worker.spec.md) 3.7, decision 2;
  [host worker supervisor](host-worker-supervisor.spec.md)). The `native-worker`
  template (runtime `worker`) stays listed beside `argus-worker`, never ready,
  with one `host_launcher` check whose detail names `argus worker setup`:
  `POST /api/fleet/workers` for `native-worker` is refused with `409
  worker_launch_host_only` because initial host setup runs on the host. Once
  a `worker` pool exists and its host supervisor is alive (`host_supervisors`
  heartbeat fresh), `GET /api/fleet/capabilities` marks it launchable (subject
  to capacity and environment checks), and `POST /api/pools/{name}/launch`,
  `POST /api/pools/{name}/scale`, `PUT`/`PATCH /api/pools/{name}`, and the MCP
  tools over them manage its desired replicas while the host supervisor starts
  and stops host `argus-worker` processes; when the host supervisor is offline,
  `launch` fails closed with `409 not_launchable` (`host_supervisor`). The
  API reconciler never calls Docker for a `worker` pool and only marks it
  `unreachable` if its supervisor goes stale while workers are wanted or live.
  Status (`GET /api/pools`, `GET /api/pools/{name}`, `inspect`) and `DELETE`
  work as for any pool; deleting removes only the definition once instances are
  terminated, and `argus worker remove` on the host stops the supervisor and
  its children. A `worker` object on a pool of another runtime is refused.
- Pools record the `template` they came from (a field in the pool's config JSON,
  no migration). The pool editor preserves every field it does not show,
  including `docker.runtime`, `docker.network`, `docker.extra_networks`, and
  `worker`.

# 4. Open Questions

- Should a launch for a pool at its cap let an orchestrator open a decision
  like `scale_pool` does? Today it is refused; `scale_pool` is the path.
- Crash between reserve and start: the reconciler's behaviour above is read from
  the code and covered only by the fake target. Is a crash after the container is
  created but before the instance is marked `running` (or a target that creates
  and then errors) proven never to yield two containers for one instance, on both
  Docker and Kubernetes? Untested against a real daemon.
- Should a lost-response retry be distinguishable from a foreign change (e.g. an
  idempotency key echoed in the result), instead of reading `desired_replicas`
  after `stale_pool`?
- Registry reachability and image pullability are not probed, so a template image
  must already be on the node.
- Should an orchestrator be allowed to create a *new* pool (from a template only)?
  Taken as yes, bounded as above; confirm before relying on it.

# 5. Constraints

- Single-node (single-node spec): no new service, table, or migration; state is
  `pools` and `instances`.
- All writes through `Database.write()`, time from `tx.now`; the target is
  never called inside a write transaction.
- MCP holds no logic: it forwards to REST with the caller's token.

# 6. Implementation Consequences

- `argus_core.fleet`: `Check`, `TargetCapability`, `PoolCapability`,
  `FleetCapabilities`, `LaunchRequest`, `LaunchResult`, `WorkerOptions`.
- `fleet/targets.py`: `Target.probe()` and `Target.image_present()`.
- `fleet/capabilities.py` (discovery), `fleet/service.launch`, two routes in
  `fleet/routes.py`, two tools in `mcp_server.py`, OpenAPI and client regenerated.
- `fleet/capabilities.load_environment` / `environment_checks`: the environment
  checks for `worker` pools, shared by discovery, launch and the reconciler's
  `_act` start gate; `registers_command_guard` checks managed settings.
  `Target.read_image_file` (Docker: a `--pull=never --network=none` throwaway
  `cat`; Kubernetes and in-process: not verifiable).
- `fleet/templates.py`, `POST /fleet/workers`, `GET /fleet/templates`, MCP
  `list_worker_templates` / `create_worker`; `Target.probe` reports whether the
  daemon shares this filesystem; `Target.labeled_images`; `PoolUpsert.template`.
- Dashboard: `views/Agents.tsx` / `views/GuidedWorker.tsx` (guided form,
  advanced foldout) and `Pools.tsx` / `PoolEditor.tsx` (editor preserves hidden
  settings).
- Tests: scopes, discovery available/unavailable, launch success and each
  refusal (including `worker_launch_host_only`, each environment check, the
  per-project blocking rule, and the reconciler not starting), MCP, and the
  view's pure state logic.

## Verification boundary

- Commands: `uv run pytest -q -p no:cacheprovider apps/api/tests/test_launch.py apps/api/tests/test_docker_target_probe.py apps/api/tests/test_templates.py packages/core/tests/test_docker_extra_networks.py`; `make test` also runs `apps/dashboard/src/launch.test.ts` and `apps/dashboard/src/views/GuidedWorker.test.tsx`.
- Verified: unit and fake-API level; launch success and refusals against a fake runtime and probe.
- Not verified: launches on a real Docker daemon (`make test-docker` is not part of the commands above), Kubernetes, and production.
