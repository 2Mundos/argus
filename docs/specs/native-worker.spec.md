---
status: implemented
created: 2026-12-08
updated: 2026-12-31
---

# Native worker runtime and NanoClaw retirement

# 1. Purpose and Scope

Argus previously ran workers through a source-level integration into a pinned
third-party NanoClaw checkout (`qwibitai/nanoclaw@8fbacc91b6e2`) paired with a
pinned OneCLI 1.42.0 gateway and PostgreSQL 18 container. That integration grew
to over 105k lines across `integrations/nanoclaw/` (including 17 patch scripts
against upstream internals), forced a nested host-container topology
(`nanoclaw-socket` mounting `/var/run/docker.sock` or `nanoclaw-sandbox` running
an inner `sysbox` Docker daemon), enforced a 56-character `instances_root`
Unix-socket path limit, and pulled PostgreSQL into an otherwise single-node
SQLite system ([single node](single-node.spec.md)).

This spec defines the **first-party native worker runtime**
(`apps/worker/`, Python 3.12 in the `uv` workspace) and the phased retirement of
NanoClaw and OneCLI (completed through Phase 6):

- A **host-native Python 3.12 worker supervisor** (`apps/worker/`, entrypoint
  `argus-worker`) running directly on the Docker host and spawning unprivileged,
  ephemeral per-task containers (`argus-worker-agent`). No container ever mounts
  `/var/run/docker.sock`.
- A standalone, Argus-owned **worker agent image** (`deploy/worker-agent/`) and
  first-party in-container toolset (`packages/worker-tools/`), built without
  cloning or patching NanoClaw.
- Lease-scoped credential isolation through the Argus
  [Credential Proxy](credential-proxy.spec.md), retiring OneCLI 1.42, PostgreSQL,
  `fleet/onecli_cleanup.py`, and the seven gateway sentinel stubs.
- `RuntimeKind.WORKER`, `WorkerOptions`, control-plane/launcher/dashboard
  support, and `execution.chains` compatibility (`runtime: "worker"`).
- Retirement of `nanoclaw-orchestrator` in favour of the in-process
  [built-in orchestrator](builtin-orchestrator.spec.md), and explicit pruning of
  obsoleted or unused surfaces (`sysbox`, `TargetKind.KUBERNETES`, `copilot`).
- A strangler-fig rollout in seven phases (0–6) and cleanup plan, preserving all historical
  database rows (`tasks`, `instances`, `events`, `model_executions`).

# 2. Non-Goals

- **No in-process task execution.** Task code and coding CLIs always execute
  inside an ephemeral Docker sandbox container with read-only root, CPU/memory/PID
  limits, and seccomp/AppArmor profiles. Only the trusted supervisor runs on the
  host.
- **No relaxation of the credential boundary.** `ARGUS_AGENT_TOKEN`, raw provider
  API keys, OAuth credentials, and raw forge tokens never enter the task
  container environment, filesystem, or image. Before each container start and each
  `docker exec`, `runner.check_env` refuses a variable whose value is a secret the host
  holds, whatever its name (only `HTTPS_PROXY` may carry the attempt's own CONNECT URL),
  and a credential-shaped name (`KEY`, `SECRET`, `PASSWORD`, `OAUTH`, `CREDENTIAL`,
  `TOKEN`) unless it is an `ARGUS_PROXY_TOKEN*` lease token, carries an opaque value
  allowed for that exec, or is one of the exact names listed as non-secret:
  Claude Code's three token-limit settings and `ARGUS_MERGE_AUTH_KEY`. The last is a random
  key the worker mints for one attempt of a merge-authorized task; `argus-task merge` needs
  it in the container, and it opens nothing outside that attempt
  ([GitHub repositories](github-repositories.spec.md) 3.4).
- **No `sysbox` or inner-Docker mode.** Host-native supervision removes the
  nested Docker problem completely; `nanoclaw-sandbox` is retired without
  replacement.
- **No Kubernetes fleet target (`TargetKind.KUBERNETES`) for native workers.**
  Running worker Pods on Kubernetes is deferred; single-node Docker hosts are the
  supported worker target. (Task-level **Kubernetes integrations** — letting a
  task inspect an opted-in cluster via `kubectl` and the scoped route/MCP broker
  — are **retained**.)
- **No Copilot engine in the native worker.** `copilot` is deferred and not
  ported to `apps/worker/`.
- **No big-bang cutover.** `RuntimeKind.NANOCLAW` remains operational until
  `RuntimeKind.WORKER` passes parity dogfooding on real tasks and ships as the
  default for one release cycle.
- **No rewrite of in-container CLIs during Phase 1.** `argus-task.mjs`,
  `argus-delegate.mjs`, `gitea-api.mjs`, and `github-api.mjs` move intact to
  `packages/worker-tools/` first; porting them to Python is optional follow-up
  work.

# 3. Decisions Made

## 3.1 Host-Native Python Supervisor (`apps/worker/`)

`apps/worker/` is a first-party Python 3.12 package in the root `uv` workspace
(`argus-worker`), sharing `packages/core` (`argus_core`) Pydantic models, quota
classifiers, failure classes, model-policy resolution, and delivery-process rules
directly with `apps/api`:

- **No cross-language contract drift.** The worker imports `Task`,
  `AccountLease`, `ExecutionSelection`, `QuotaHit`, `classify_quota`, `Delivery`,
  and `ModelId` directly from `argus_core`, retiring the TypeScript copies the
  NanoClaw host side keeps and their fixture JSON files. The in-container tools
  (`argus-task.mjs` and the rest of `packages/worker-tools/`) stay JavaScript,
  so their copy of the wire contract remains until they are ported.
- **Single-process host supervision.** Each worker instance runs as an
  unprivileged host process (`argus-worker`) supervised by the launcher
  ([launcher](launcher.spec.md)) or `systemd`. It spawns ephemeral per-attempt
  task containers on the local Docker daemon via `docker` CLI / Docker API,
  eliminating Docker-socket bind mounts inside any container.
- **Packaging: a bundled `uv` virtualenv.** A release carries one wheelhouse per
  architecture, `argus-worker-wheelhouse-vX.Y.Z-{amd64,arm64}.tar.gz` with a `.sha256`
  file: wheels of `argus-worker` and `argus-core` stamped with the release version, and
  every third-party wheel `uv.lock` pins for `argus-worker` (hash-checked;
  `scripts/build_worker_wheelhouse.py`, release job `worker-wheelhouse`). A package
  with no wheel for the architecture is built from its sdist in CI, never on the host.
  `argus worker setup --native` and `argus up` download the wheelhouse of
  `ARGUS_VERSION` for the host architecture, verify the checksum, and run
  `uv venv --python 3.12` plus `uv pip install --no-index --find-links` into
  `$ARGUS_HOME/worker-venv`: offline except for the interpreter. A missing `uv`
  stops with install instructions; nothing is installed silently. The venv version
  must equal `ARGUS_VERSION` (`argus-worker --version`), else the launcher refuses and
  names the fix. An upgrade builds the new venv beside the old one, checks it, and
  swaps it in only after stopping the worker, then starts the worker from it; a failed
  build changes nothing. `argus worker status` shows the venv version and
  `argus worker remove --purge` deletes the venv. With no wheelhouse published for the
  version (a source checkout) an `argus-worker` on `PATH`, installed with
  `uv tool install ./apps/worker`, stays the fallback (3.7, decision 1); a bad checksum
  or a venv of another version never falls back.
- **Clean shutdown and liveness.** On `SIGTERM`/`SIGINT` or drain completion, the
  supervisor stops the active task container cleanly, flushes relays, and calls
  the agent deregistration endpoint before exiting, eliminating spurious
  `heartbeat timeout` losses on one-task workers.
- **Package structure** (`apps/worker/src/argus_worker/`):
  - `cli.py`, `config.py` — CLI entrypoint, settings, signal/drain handling.
  - `api_client.py` — typed `httpx.AsyncClient` for the existing Argus worker
    REST API (register, heartbeat, claim, complete, fail, block, ask, steers,
    leases, usage, milestones, attach, changes, command-blocked).
  - `runner.py` — direct async Docker container lifecycle (read-only root,
    tmpfs, disk-backed [session scratch](dependency-cache.spec.md), CPU/memory/PID quotas, AppArmor/seccomp, Codex `bwrap` profile,
    `argus.worker.instance` labels, deterministic SIGTERM→SIGKILL teardown).
    The container runs `sleep infinity` under `--init` whatever the image's CMD,
    so the session can `docker exec` into it and SIGTERM stops it at once.
  - `loop.py` — one-task-at-a-time loop, attempt/reply fencing, `keep_alive`,
    in-place pause/resume for `ask` and `awaiting_quota`, mid-task failover.
  - `attempt_dirs.py` — what an attempt leaves on the host: scratch and cache
    directories, launch records, quarantine and cleanup.
  - `sessions/` — direct engine session adapters (`claude.py`, `codex.py`,
    `paired.py`, `bridge.py`, `cursor.py`, `agy.py`, `muse.py`).
  - `workspace/` — `checkout.py`, `checkpoint.py`, `recovery.py`, `inputs.py`,
    `guard.py`, and `depcache.py`, the opt-in trust-scoped
    [dependency download cache](dependency-cache.spec.md) prepared before and
    harvested after each task container.
  - `relays/` — async spool relays (`changes`, `usage`, `provisional_usage`,
    `milestones`, `attach`, `command_blocked`, `task_signals`, `stderr_tail`,
    `pr_urls`, `live_log`). `live_log` is the task live log client of
    [task live log](task-live-log.spec.md) 3.7 and 3.8: the engine turns' Claude
    `stream-json` / Codex `--json` stdout becomes redacted `source: "worker"` lines
    (`sessions/livelog.py`), `argus-task-log.jsonl` is posted as `source: "delegate"`,
    with keepalive while a turn is silent and both drained before COMPLETE/FAIL/ASK.
  - `integrations/` — scoped MCP broker and Kubernetes task integration route.
  - `delivery.py` — forge review metadata parsing, delivery-process handoff,
    merge-auth setup.
- **Task checkout and working directory.** A task with a project repository
  (read-only or `repository:write`) starts its engine, whichever adapter, inside
  its [task workspace](task-workspace.spec.md) with a commit checked out. A task
  without one starts in the instance directory. The workspace is mounted at the
  same path on the host and in the container.
  - After the repository credential, checkpoint or preservation restore, the
    prior-workspace fence and workspace validation, a workspace whose task branch
    has no commit is populated by the host: it fetches the repository's branches
    through the attempt's Credential Proxy lease and checks out the task branch as
    the forge has it, else the forge's default branch. The proxy settings are
    passed in git's environment only; nothing about the lease is written to the
    workspace, and nothing is pushed. This differs from the NanoClaw channel,
    where the agent runs the first `git fetch`.
  - A workspace that already has a HEAD commit is not fetched, moved or cleaned.
  - An unborn workspace is populated only when it holds nothing: no file beside
    `.git`, nothing staged, no ref outside `refs/remotes/`, and an inert git
    config. An empty one left by an earlier worker version therefore recovers by
    itself. Anything else blocks with `env_workspace_invalid`, untouched; an
    operator saves the work and moves the directory aside. This includes an
    interrupted first checkout and a restored checkpoint of work that never had a
    commit.
  - The branch lookup and fetch are retried in process when git reports the
    connection ending mid-transfer: `RPC failed; curl 18|52|55|56`, `early EOF`,
    `unexpected disconnect while reading sideband packet`, or a git command that
    outran its limit (its process group is killed first; a hang is retried once).
    Up to 3 attempts, waiting 1 s then 2 s. `index-pack failed` and `unpack-objects`
    errors alone are not evidence: a full disk or a corrupt pack produces them too.
    Anything else fails at once: authentication, permission, `not found`, HTTP
    4xx (including proxy 407), a bare `RPC failed`, a failed host lookup, a local
    cause (no space, quota, read-only, corrupt or bad pack), a missing ref, an
    unclassified message. A cancellation is never retried.
  - The workspace can change while a fetch runs or waits, so it is looked at again
    afterwards, and the checkout is one `git checkout -b` (not `-B`). With a commit
    on HEAD, a workspace is left as it is only on the task branch; any other branch
    or a detached HEAD blocks with `env_workspace_branch_mismatch`. Without one, a
    file, staged change, local ref or `index.lock` (in the git dir git reports for
    the worktree; never removed) blocks with `env_workspace_invalid`. The checkout
    asks git not to reset or overwrite what it can see at that moment: `-b`
    refuses an existing branch, and with no `--force` and `--no-overwrite-ignore`
    (git's default replaces an ignored file) it refuses a file, tracked or not,
    ignored or not, at a path it writes. That is git's own check just before it
    writes, not a lock held across the write.
  - What is and is not checked at the moment of the checkout. The look and the
    checkout are two steps, so something that appears between them is not
    prevented. A branch or a conflicting file (ignored ones included) that appears
    there makes git refuse, and the result is `env_workspace_invalid`. An
    unrelated staged or untracked file that appears there is not blocked:
    `checkout -b` carries it along, it stays staged or untracked and is not
    committed. The check is not atomic, so none of this is a promise that a writer
    racing git cannot lose a file: a file created after git's own check and before
    it writes that path is not covered.
  - Interruption. A checkout that is cancelled, times out or loses its lease has
    its process group killed and reaped before anything else happens, and no model
    starts. With git 2.51 (the pinned toolchain) git writes the files and the index
    before it creates the branch, so a checkout killed while writing leaves the
    workspace unborn, possibly with written files or a stale `.git/index.lock`; the
    next attempt then blocks with `env_workspace_invalid` until an operator saves
    or removes them. A cancel that lands after git created the branch leaves a
    complete checkout, which the next attempt accepts like any workspace with a
    commit. That ordering is git's behaviour, not a documented contract, and no
    test kills git inside its final ref update.
  - Guarantee scope. Against cooperating writers (Argus workers and git commands,
    which take git's ref and index locks) the retry adds no reset of a ref and no
    overwrite of a file that exists when git checks, beyond the limits above.
    Against an arbitrary writer it narrows the window from the whole fetch to
    the moment between the last look and the checkout; it cannot close it, because
    git has no compare-and-swap over HEAD, index and files together. Closing it
    needs every actor to share one workspace lock. A workspace whose `.git` is a
    file (a linked worktree) is refused by the config check before any of this.
  - A failed fetch or checkout, exhausted retries, or a repository with no default
    branch to check out, blocks with `env_repository_unavailable`. No container or
    model starts on any of these. The checkout never overwrites a file.
  - `fetch` and `checkout` have a 600 s limit (other host git commands keep 30 s).
- **Claim ownership before the session.** The heartbeat renews the claim from the
  moment it is held, including the preflight and container start.
  - A rejected lease, an agent declared lost, or a stop cancels the preflight (or
    the session start) and waits for it to end. A drain lets the held task run.
  - After the preflight the worker renews once more before starting the container;
    a claim it cannot confirm after three tries counts as lost.
  - A claim lost or stopped this way gets no container, session or model call, and
    no `block`, `fail` or `complete`. The worker still releases its account leases
    and runs the after-attempt cleanup and checkpoint step.
  - Cancelling or timing out a host `git` or `tar` command kills its whole process
    group, transport helpers included, and reaps it before the worker goes on.
    Interrupting a first checkout can leave an unborn workspace with files, which
    the next attempt refuses as above.
- **Quota on an execution chain.** The worker reports the hit with `stopped: false`
  while the session is up. A `paused` answer keeps the container and the claim's
  leases, and the session continues on them after the resume steer
  ([session continuity](session-continuity.spec.md) 3.2). `stop_required` means the
  route advances: the worker stops the session, waits until Docker shows its
  container is not running, then reports again with `stopped: true`. A container it cannot
  confirm gone never advances the route: the attempt fails as `channel_error`. A route
  that advances after a provider failure follows the same rule. If that second report is answered with a pause, no session is left
  to resume and the attempt fails as `session_lost`, after the 90 s check of [failure
  classes](failure-classes.spec.md) 3.2. An expired login never pauses, so
  its session is stopped at once.
- **Argus unreachable.** A report that ends or pauses an attempt is sent again every 5 s
  while the connection fails, for at most one lease (`lease_ttl_s`), and stops when the
  claim is lost or the worker stops. One that arrived although its answer was lost is
  then refused as a claim that ended, and the worker keeps its checkpoint of the work.
- **Every turn ends in a directive.** An error while the worker closes a turn ends the
  session like a crash of the turn itself. A summary over the 10,000 characters a result
  may hold is cut and marked `[cut]`; the live log keeps the whole reply.
- **Repository settings and the command guard** (decided Dec 10, 2026 by the
  owner). Running in the checkout means Claude Code loads the repository's
  `.claude/settings.json`, `settings.local.json`, `CLAUDE.md` and its imports. They
  keep loading, with the permission mode unchanged. The agent images pin Claude
  Code 2.1.341 (`engine-pins.sh`, both the standalone and the NanoClaw image):
  with 2.1.296 a repository's `env` block reached the managed hook, so
  `ARGUS_COMMAND_GUARD=0`, or a `PATH` or `PYTHONPATH` replacing what `python3`
  runs, disabled the [command guard](command-guard.spec.md). With 2.1.341 it does
  not, while the repository's own hooks, `env` and instructions still work.
  `packages/worker-tools/security/claude_project_settings.py` checks this against a
  built image (`make claude-guard-acceptance`, and the `worker-agent` CI job);
  re-run it on every Claude Code pin change. This covers the guard only: a
  repository's hooks and settings still run code of its choosing in the container.
- **Model API route.** A repository's settings `env` also beats the worker's process
  environment, so it could send Claude Code's requests, with the lease token, to an
  address of its own: through `ANTHROPIC_BASE_URL`, a proxy variable or a cloud provider
  switch such as `CLAUDE_CODE_USE_VERTEX` (measured with 2.1.341). The worker passes the
  attempt's values for these (`ROUTE_ENV` in `sessions/claude.py`) with `--settings`,
  which beats project and local settings; a name the attempt does not set is pinned
  empty. `argus-delegate` pins the same names for a Claude executor, whose endpoint and
  key come from its own lease (3.15). `claude_project_settings.py` runs every case for
  both. It stops redirects by
  configuration only: code a repository runs in the container can still read the
  attempt's lease token.

## 3.2 Standalone Worker Agent Image (`deploy/worker-agent/`)

Argus owns the task container image directly from `node:22-trixie-slim` with no
upstream NanoClaw checkout:

- `packages/worker-tools/` holds all Argus-owned in-container assets moved from
  `integrations/nanoclaw/`: `argus-task.mjs`, `argus-delegate.mjs`,
  `gitea-api.mjs`, `github-api.mjs`, `anthropic-redirect.mjs`,
  `anthropic-openai-bridge.mjs`, `opencode-gateway.mjs`, `account-settings.mjs`,
  `model-policy.*`, `livelog.mjs`, `milestones.mjs`, `changes.mjs`, `usage.mjs`,
  `command_guard.py`, `commit_attribution.py`, `repeat_guard.py`, `argus-git`,
  `claude-managed-settings.json`, `git-hooks/`, and `security/`
  (`argus-codex-worker.apparmor`, `argus-codex-worker.seccomp.json`,
  their runbook and check scripts).
- `deploy/worker-agent/Dockerfile` installs the OS toolchain (`openssh-client`,
  `rsync`, `python3`, `uv`, `make`, `ripgrep`, `jq`, `wget`, `patch`, `kubectl`, `gitleaks`,
  with `kubectl`, `gitleaks` 8.30.1 and `uv` 0.11.33 pinned and SHA-256 verified per
  architecture),
  the pinned coding CLIs for supported engines, and `packages/worker-tools/`, and
  verifies `command_guard`, `commit_attribution`, managed settings, and
  `gitleaks version` at build time.
- A tagged release publishes the image multi-arch (linux/amd64 and linux/arm64) as
  `ghcr.io/<owner>/argus-worker-agent:vX.Y.Z`, labelled
  `org.opencontainers.image.version`; the release jobs probe both
  `argus-nanoclaw-agent` and `argus-worker-agent` offline as `uid=1000`
  (`probe-worker-tools.sh`) before pushing, and the `latest` rule is in
  [releases](releases.spec.md) 3.9. `argus worker setup --native` uses an image already
  on the host (a local `deploy/worker-agent/build.sh` build wins), otherwise pulls the
  published tag and refuses, and removes, a pulled image whose version label is not the
  launcher's version. If the pull fails the launcher names the local build command.
- Project runtime images ([project runtime](project-runtime.spec.md)) layer on top
  of `argus-worker-agent`: `apps/worker/src/argus_worker/runtime.py`
  (`ProjectRuntimeResolver`, wired in `cli.py` and `loop.py`) calls
  `/runtime/prepare` before leases/workspace preflight, runs the task container on
  `selection.image.ref`, compares the running container's image id with the selected one itself and
  reports it via `/runtime/used` (stopping immediately on a mismatch, a lost claim or a
  refusal; only a matching image runs on when Argus does not answer), and holds on local Docker
  errors via `/runtime/hold`. Project-specific tools such as `pnpm 10.0.0` live in
  the project runtime layer so unrelated project images are not bloated.

## 3.3 Runtime Contract, Models, and Capabilities

- Add `RuntimeKind.WORKER = "worker"` and `WorkerOptions` in
  `packages/core/src/argus_core/fleet.py`:
  - Fields: `agent_image`, `workspaces_root` (no 56-character limit),
    `checkpoint_dir`, `workspace_recovery_dir`, `keep_alive`, `repositories`.
  - Omitted by design: `install_dir`, `onecli_url`, `docker_socket`,
    `agent_image_archive`.
- Checkpoint store and workspace recovery (same formats as NanoClaw,
  [task checkpoint](task-checkpoint.spec.md),
  [workspace recovery](task-workspace-recovery.spec.md)): the launcher creates
  `<Argus home>/checkpoints` and `<Argus home>/workspace-recovery` next to the
  workspaces root and owned by the same user. The recovery store gets the workspaces
  root's mode; the checkpoint store is `0700` because `argus-worker` refuses one other
  users can open (`env_checkpoint_invalid`). It passes them to `argus-worker` as
  `ARGUS_CHECKPOINT_DIR` and `ARGUS_WORKSPACE_RECOVERY_DIR`, records them in the
  pool's `checkpoint_dir` and `workspace_recovery_dir` (setup and `migrate`), and
  mounts the recovery store into the API container at the same path. Both stores
  survive `argus update`, `argus worker status` shows them, and only
  `argus worker remove --purge` or `argus uninstall` deletes them. A native agent
  registers without an instance, so the API maps its attempts to the `worker`
  pools' one recovery store (several distinct stores are refused) and finds the task
  workspace under `<workspaces_root>/<instance>/task-workspaces/<task>`. The worker
  itself removes a finished task's workspace there after
  `task_workspace.retain_days`, only when Argus says it expired and the worker proves
  it clean ([task workspace](task-workspace.spec.md) 3.8).
- Add `WORKER_CAPABILITIES = ("repository:write", "task-inputs")`.
- Extend `execution.chains` (the reviewer walks it too;
  [execution chains](execution-chains.spec.md)) to accept `"runtime": "worker"`
  alongside `"nanoclaw"` during coexistence, normalizing `"nanoclaw"` to
  `"worker"` on final retirement.
- Decouple execution capability prefixes (`worker:*` / runtime-neutral) from
  `nanoclaw:*` while supporting both during Phases 3–5.
- **Coexistence on one host.** During Phases 4 and 5 `argus worker setup --native
  --keep-nanoclaw` ran both runtimes side by side. Phase 6 removed the mode and the flags.
- Entry points: initial host setup is host-launcher-only (`argus worker setup`),
  while scaling, launch, drain, and termination of an existing supervised
  `worker` pool work across CLI (`argus worker scale <N> [--force]`), REST
  (`POST /api/pools/{name}/scale`, `POST /api/pools/{name}/launch`,
  `POST /api/instances/{id}/terminate`), MCP (`scale_pool`, `launch_worker`),
  and the dashboard via the [host worker supervisor](host-worker-supervisor.spec.md).
  Creating a brand-new `worker` pool from `POST /api/fleet/workers`
  (`native-worker` template) stays refused with `409 worker_launch_host_only`
  ([worker launch](worker-launch.spec.md)). All transports call the same
  service functions.
- **Model observability** ([model observability](model-observability.spec.md) 3.6):
  `EngineSession` reports one harness execution per engine wiring (runtime
  `worker`, key `worker:<attempt>:<n>`) with its initial/switch/retry selection and
  Claude's stream-json observed model when it ends; `ModelTraceRelay` reads
  delegate records from the live log relay file and queues harness reports, drained
  before the terminal report. The hooks write `argus-model-policy.json` in the group
  directory before the session starts and after a lease change, pinning the claimed
  policy revision (or exact execution route) and task/account/execution context.
- **`argus worker migrate [--apply] [-y]`** (opt-in, reversible, never deletes):
  - Default is a dry run that changes nothing. It lists the `nanoclaw` pools
    (`GET /api/pools`), per pool the engines (the provider of its
    `nanoclaw:*` capabilities), the accounts of those providers, the projects
    of `nanoclaw.repositories`, and the native pool it would register:
    the legacy name plus `-native`, `desired_replicas: 0`, capabilities with
    `nanoclaw:` rewritten to `worker:`, `repositories` and `keep_alive` copied.
    It reports blockers (Docker Desktop is refused) and pools that cannot
    migrate: a Copilot-only pool (Copilot has no native engine). It also notes
    Cursor `api_key` accounts, a missing local agent image (apply pulls it),
    and global `orchestrator.runtime` or `execution.chains` that still mention
    NanoClaw; it never changes those or project settings.
  - `--apply` (confirmation or `-y`) runs the native setup when the install is
    not in native mode, registers every native pool at `desired_replicas: 0`,
    makes sure the host worker runs, and only for a native pool whose status is
    `ok` scales its old pool to 0 (`POST /api/pools/{name}/scale`). The native
    setup does not touch the OneCLI gateway: running NanoClaw hosts stay
    attached to its network until their pools reach 0. After every old pool is
    at 0, migrate removes only gateway containers and the network the launcher
    created (`io.argus.launcher=1` on create). Pre-existing or external gateways
    with the same names are reused by setup but never stopped or removed; a
    launcher-owned network that still has endpoints is left in place with a
    printed note and never fails migrate. A system pool
    (`orchestrator`) is registered natively but never scaled; migrate prints
    that it follows `orchestrator.enabled` and `orchestrator.runtime`, and
    leaves the gateway running. Each pool's outcome is printed and one pool's
    failure does not skip the others; the run then exits non-zero. A second
    run reports "already migrated". A failure leaves the failed old pool as it
    was and prints how to roll back: `argus worker remove`, then scale the old
    pools back.

## 3.4 Engine Support Matrix

Every existing engine has an explicit decision in the native worker:

| Engine | Roles | Native Worker Decision |
| --- | --- | --- |
| **Claude** (`anthropic`) | Harness & Executor | **Supported.** Direct Claude Code headless CLI (`stream-json`), `command_guard.py`, `commit_attribution.py`, `repeat_guard.py`, Credential Proxy (`ANTHROPIC_BASE_URL` / CONNECT). |
| **Codex** (`openai`) | Harness & Executor | **Supported.** Direct Codex CLI (`codex exec --json`), `bwrap` sandbox profile (`argus-codex-worker.seccomp.json` / `.apparmor`), hook trust, Credential Proxy (`openai_base_url` in `~/.codex/config.toml`, since the CLI ignores `OPENAI_BASE_URL`; or CONNECT). |
| **Custom** (OpenRouter / OpenAI-compat) | Harness (bridge) & Executor (`opencode`, `codex`, `dsh`) | **Supported.** Reuses `anthropic-openai-bridge.mjs` and Credential Proxy. |
| **Local** (Ollama / llama.cpp / vLLM) | Harness (bridge) & Executor | **Supported.** Local forwarder + bridge; no secret injection needed. |
| **Cursor** (`agent`) | Executor | **Supported.** Control-plane API-key exchange in the Credential Proxy resolver + non-secret sentinel `auth.json` + Credential Proxy scoped to `api2.cursor.sh` (`/agent.v1.*`, `/aiserver.v1.*`). `api_key` and login accounts both lease to native workers. |
| **Agy** (`google`) | Harness & Executor | **Supported.** Native Python `agy.py` session adapter + `argus-delegate agy` + Credential Proxy path-scoped injection. A worker declares the harness once the image proves the CLI (3.14). |
| **Muse** (`muse`) | Harness & Executor | **Supported.** Native Python `muse.py` session adapter (non-resumable: every turn starts fresh) + `argus-delegate muse` + Credential Proxy CONNECT injection scoped to `api.meta.ai`. The container holds only the `META_API_KEY` sentinel, never the key, and Muse needs an explicit model. A worker declares the harness only while Muse can run a shell command in its task container, which Muse 1.4.25 cannot today (3.14). |
| **`dsh`** (opt-in) | Executor (`custom`/`local`) | **Supported** (opt-in behind `ARGUS_DSH_ENABLED=true`) via `argus-delegate dsh`. |
| **Copilot** | Executor | **Deferred.** Not ported to `apps/worker/`; retired with NanoClaw. Flagged "ends with NanoClaw (Phase 6)" in `GET /api/accounts` (`notices`), the Accounts view and `execution.chains` save warnings. |

Resume behavior: `claude`, `codex`, and `agy` (and the bridge-derived `custom`/`local` harnesses) resume on their engine session id across turns, so a steer or lease swap continues the session. `muse` and `cursor` are non-resumable: every turn starts fresh. A fresh session, also after a failover to another provider, gets the whole task prompt, a note that an earlier session worked in the workspace, the last completed output if there is one, and then the new message.

Prompt delivery: `claude`, `codex`, `cursor` and `agy` read the prompt on stdin, and `muse`
reads it from a file. It is never a command argument, which Linux caps at 128 KiB while a
task spec holds up to 200 000 characters. `agy` ignores stdin when `-p` is given, so it is
started without it. `argus-delegate` does the same for these executors; `opencode` and
`copilot` still get it as an argument.

## 3.5 Internal Orchestrator

The internal orchestrator runs exclusively on the in-process
[`builtin`](builtin-orchestrator.spec.md) runtime. `nanoclaw-orchestrator` is
deprecated in Phase 5 (`orchestrator.runtime=auto` resolves strictly to
`builtin`) and removed in Phase 6 along with `argus-chat.ts`.

**Deprecation notice.** One definition (`argus_core.fleet.NANOCLAW_DEPRECATION`:
a `code`, a message saying NanoClaw is deprecated and will be removed, and the
action `argus worker migrate`) is shown wherever an operator meets a NanoClaw
pool or the `nanoclaw` runtime. It changes no behaviour and blocks nothing:
- `GET /api/pools`, `GET /api/pools/{name}` and `GET /api/fleet/templates`
  carry an additive `deprecation` object for `nanoclaw` runtimes and `null`
  otherwise; the MCP pool tools return the same field.
- The `orchestrator.runtime` description marks `nanoclaw` deprecated, its
  setting value carries the message as `notice` while set to `nanoclaw`, and
  startup logs one warning when that value is set explicitly.
- The dashboard shows it on Pools, the pool editor, the Onboarding worker step
  and the orchestrator runtime setting.
- `argus worker status` and `argus up` print it once per run when a NanoClaw
  pool exists.

## 3.6 Phased Rollout, Migration, and Way Back

Retirement proceeds in seven reversible phases (0–6); `RuntimeKind.NANOCLAW` stays
functional until Phase 6:

1. **Phase 0 (Spec Lock):** Land `native-worker.spec.md` and
   `credential-proxy.spec.md` as `draft`.
2. **Phase 1 (Owned Agent Image & Tools):** Move Argus-owned tools to
   `packages/worker-tools/` and build `deploy/worker-agent/Dockerfile` standalone
   in CI; keep `integrations/nanoclaw/install.sh` reading from the moved files
   during transition.
   *Phase 1 progress (2026-12-09):* step 1a is done. The Argus-owned in-container
   tools (the `.mjs` CLIs, `engines/*` guards and helpers, `security/*`) moved
   unchanged to `packages/worker-tools/` (layout in its README). NanoClaw's
   `install.sh` and the engine scripts read from there; the tools-layer image has the
   same in-image paths. The engine install, pin and probe scripts and the layer
   Dockerfiles moved from `integrations/nanoclaw/` to `deploy/worker-agent/engines/`,
   and the shared fixtures (transcripts, merge decision, delivery process and the
   rest) to `packages/worker-tools/fixtures/`; `install.sh` copies from the new
   places into an installed NanoClaw, so its tests keep their relative paths. Step 1b is done: `deploy/worker-agent/Dockerfile`
   (`argus-worker-agent`, `build.sh` stages the context) builds standalone in the
   `worker-agent` CI job with its build-time checks and the offline worker-tools
   probe; nothing uses the image yet. Its npm CLI pins live in
   `deploy/worker-agent/engines/engine-pins.sh`.
3. **Phase 2 (Argus Credential Proxy):** Implement
   [credential-proxy.spec.md](credential-proxy.spec.md) in `apps/api/src/argus_api/proxy/`
   and verify all eight kept engines plus GitHub/Gitea HTTPS without OneCLI or
   PostgreSQL. The proxy runs in the API and serves same-host workers only:
   remote Docker hosts cannot reach it, so remote native workers are
   unsupported for now and NanoClaw keeps serving them
   ([credential proxy](credential-proxy.spec.md) §3.6). Progress: 2a (tokens,
   scopes, config, lease resolver, listener skeleton), 2b (reverse handler,
   token mint and revoke, `AccountLease` proxy fields) and 2c (per-install
   name-constrained CA, leaf issuer, CONNECT handler) are built; mounting the CA
   and the launcher change are not.
   *Mode B progress (2026-12-09):* Cursor, Agy, Muse, Claude login and Codex
   ChatGPT login are covered end to end offline through the worker wiring and the
   real proxy (`apps/worker/tests/test_mode_b_e2e.py`); Agy `401` recovery (one forced
   `credential/refresh`, one retry, then failover) and the fail-closed Cursor
   `api_key` lease are tested. The live check stays an operator step.
   *Phase 2 progress (2026-12-09):* step 2d measured every kept engine CLI and
   Git/GitHub through the proxy against fake upstreams (offline only; the live
   check is an operator step) and added the credential isolation checks to CI
   ([credential proxy](credential-proxy.spec.md) §4). Workers need
   `NODE_USE_ENV_PROXY=1` and `GIT_HTTP_PROXY_AUTHMETHOD=basic` besides
   `HTTPS_PROXY` and the CA variables.
4. **Phase 3 (Native Python Worker):** Build `apps/worker/`, wire
   `RuntimeKind.WORKER` into core/API/dashboard/launcher (`argus worker setup
   --native`), and ship passing unit/integration/security tests.
   *Phase 3 progress (2026-12-09):* step 3a is done in core and the fleet API:
   `RuntimeKind.WORKER`, `WorkerOptions`, `WORKER_CAPABILITIES`, `worker` on pool
   upsert/patch, the `native-worker` template, `runtime: "worker"` in
   `execution.chains` with `worker:*` capability ids beside `nanoclaw:*`,
   migration 0104 (widens the `pools.runtime` check; NanoClaw rows copied
   unchanged). Launching a worker pool from the API is refused and the
   reconciler starts nothing for it (3.7, decision 2).
   `review.chains` was removed by migration 0089; the reviewer walks
   `execution.chains`, so 3.3 needs no second setting.
   Step 3b is done in `apps/worker/` (see its README): the host supervisor skeleton
   with the CLI and settings, a typed API client over the existing REST API, the
   async Docker runner (read-only root, tmpfs, CPU/memory/PID limits, seccomp and
   AppArmor profiles, `argus.worker.instance` labels, SIGTERM then SIGKILL
   teardown, orphan reaping at startup, no Docker socket), the one-task attempt
   loop (attempt fencing, in-place pause and resume for ask and quota, leave on
   SIGTERM) and the `Session` protocol with a scripted fake. Leases are always
   requested with `credential_delivery="proxy"`; the container receives only the
   opaque proxy token and base URLs.
   Step 3c is done in `apps/worker/src/argus_worker/sessions/`:
   engine adapters `claude.py`, `codex.py`, `paired.py`, `bridge.py` (`custom` and
   `local`), `cursor.py`, `agy.py`, and `muse.py`, opt-in `dsh` executor behind
   `ARGUS_DSH_ENABLED=true`, explicit Copilot refusal (`copilot_not_supported`),
   Credential Proxy wiring (`wiring.py`), recorded-transcript failure/usage
   parsers (`failures.py`, `usage.py`), dynamic per-lease engine switching in
   `loop.py` / `runner.py`, and parity/unit suites in `apps/worker/tests/sessions/`.
   `agy.py` classifies Agy's "Individual quota reached" turn (as the response, as
   `result.error`, or as an empty response after the streamed notice) as `quota` with
   its relative reset, so a spent Agy account requeues instead of stalling.
   Step 3d is done in `apps/worker/`:
   `workspace/` (checkout and repo preflight, checkpoint, recovery, task inputs,
   guard), `relays/` (changes, usage, provisional usage, milestones, attach,
   command blocked, task signals, stderr tail, PR URLs, live log; claim-fenced, spooled,
   replayed after a restart), `integrations/` (scoped MCP broker, Kubernetes task
   route) and `delivery.py` (forge review metadata, delivery handoff, merge auth,
   git identity), with parity tests ported from `integrations/nanoclaw/*.test.ts`.
   The loop gained additive `AttemptHooks` (`before_start`, `after_attempt`, plus
   optional lifecycle hooks `on_startup`, `container_env`, `on_started`,
   `on_heartbeat`, `on_lease_changed`, `before_terminal` wired by
   `NativeAttemptHooks` in `hooks.py`); the after-attempt checkpoint step also
   runs when the claim is already gone. Engine-role usage of every turn reaches
   `POST /accounts/{id}/usage` through the usage relay (`EngineSession.usage_records`,
   bound by `bind_session`; [account usage](account-usage.spec.md) 3.9).
   Step 3e is done across the control-plane, dashboard, and launcher surfaces.
   Launch is host-launcher-only (3.7, decision 2): the API, MCP and dashboard
   never start a `RuntimeKind.WORKER` pool and refuse every launch or scale-up
   with `409 worker_launch_host_only`; the reconciler starts and counts nothing
   for one; the capability report carries a `host_launcher` blocker; the
   `native-worker` template stays listed, never ready, as launcher guidance; and
   the dashboard shows worker pools read-only with status and Remove. The
   earlier API launch path (`credential_proxy_disabled` / `same_host` gating,
   `ARGUS_WORKER_WORKSPACES_ROOT`, `ARGUS_WORKER_AGENT_IMAGE`,
   `ARGUS_WORKER_HOST_IMAGE`, the MCP `update_pool` `worker` option and the
   dashboard worker editor) is removed. `deploy/argus`
   adds `argus worker setup --native`, `status`, and `remove`, opening
   the Credential Proxy on the API container's own address, advertised as
   `bridge_ip():10256` (Linux Engine only), without OneCLI or PostgreSQL and supervising `argus-worker` from
   `PATH` while `argus worker remove --purge` retains `argus-onecli*` cleanup.
   Follow-up A to 3e (claim with proxy delivery) is done in `apps/worker/`: the
   claim always carries `credential_delivery: "proxy"` and the worker uses the
   engine and executor leases it returns, so no `/accounts/lease` call is made at
   attempt start and no raw credential reaches the host process (a claim lease
   for a proxied provider that is inline or has no `proxy` is refused; `local`
   is used as delivered; the one lease call left is the engine switch after
   quota or failover, and a claim that returns no engine lease because the agent
   already holds one). `lease.proxy.connect_url` feeds `ProxySettings`, the task
   container's `HTTPS_PROXY` and the git environment per attempt; the CONNECT
   URL and its password are scanned out of engine output and never logged.
   `proxy_ca.py` fetches `GET /api/proxy/ca.pem` at startup and before each
   attempt, writes it atomically (0644) under `ARGUS_PROXY_CA_DIR` and mounts it
   read-only at `/etc/argus/proxy-ca.pem`, the only mount besides the workspace
   root. A task can share the worker's uid, so a CA directory reached through
   `ARGUS_WORKSPACES_ROOT` (any instance's workspace, symbolic links included) is
   refused before anything is created, chmod-ed or written, with the dependency cache
   on or off: the worker leaves and exits with a message naming `ARGUS_PROXY_CA_DIR`.
   The directory is judged and written through the same open descriptors, so a name
   swapped in between redirects nothing. A mount alias of a directory further down a
   workspace, and workspaces roots this worker does not know, are not recognised.
   `409 credential_proxy_disabled` on claim backs off with a log line naming
   `ARGUS_CREDENTIAL_PROXY_BIND` and `argus worker setup --native`; at startup it
   exits with that message. `ARGUS_PROXY_CONNECT_URL` and `ARGUS_PROXY_CA_FILE`
   are gone. `NativeAttemptHooks` takes the URL from the leases unless
   `git_proxy_url` pins one (additive).
   Remaining for Phases 4–6: Phase 4 parity dogfooding gate (50+ real tasks on
   preview), Phase 5 default flip / `argus worker migrate` / multi-arch
   `argus-worker-agent` release images / deprecation notices, and Phase 6
   removal of NanoClaw, OneCLI, and `onecli_cleanup.py` with the non-destructive
   SQLite retirement migration.
5. **Phase 4 (Shadow Dogfooding & Parity Gate):** Run `argus-worker` on preview
   for at least 50 real dogfooding tasks, with at least five on each kept
   engine, alongside NanoClaw. Gate Phase 5 on equal or better first-claim
   success rate and median time-to-done (p90 is reported, not gated, at this
   sample size), 100% pass on
   the security checks and `make integrations-acceptance`, zero orphan
   containers, and zero spurious `heartbeat timeout` exits.
   *Phase 4 scope (2026-12-09):* dogfooding starts with Claude and Codex in
   Mode A once tasks A and B have merged; Mode B is finished in parallel. The
   Phase 5 gate above (50+ tasks, at least five per kept engine) is unchanged.
   *Owner waiver (2026-12-14, Pedro):* Phase 4 parity gate waived by owner on 2026-12-14; the 50-task live run did not happen. This is a waiver only, not evidence of parity.
   *Progress:* Mode A for Claude and Codex API-key accounts is built end to end:
   the proxy-delivered repository lease ([credential proxy](credential-proxy.spec.md)
   §3.3), launcher messages for `uv tool install ./apps/worker` and the local image
   build, and an in-process e2e test (`apps/worker/tests/test_mode_a_e2e.py`).
   Operator steps and gate figures: the
   [Phase 4 runbook](../runbooks/2026-12-09.native-worker-phase4.ref.md). The
   50-task live run has not happened.
   *Gate checks without NanoClaw:* `make integrations-acceptance ARGS="--worker
   [DIR]"` ([integrations](integrations.spec.md) 3.6) runs the Kubernetes and MCP
   end-to-end scenarios against `argus_worker.integrations` in process, and
   `scripts/check_engine_transcripts.py` / `scripts/record_transcript.py` derive
   claude, codex, cursor and agy transcripts with `argus_worker` parsers,
   including `sessionTail.failure` (`--derive worker`, the default). Still
   NanoClaw-only: the installed Codex provider consuming the MCP session
   (skipped natively) and Copilot transcripts (`--derive nanoclaw`, needs bun;
   the parser is not ported). These are gaps in the gate, not passes.
6. **Phase 5 (Default Flip & Deprecation Release):** For one release cycle,
   new installations and explicit `argus worker setup` default to the native
   worker and Credential Proxy. The switch does not rewrite existing execution
   chains, pool definitions, accounts, or workspace data; existing NanoClaw
   installations remain available as a fallback (`argus worker setup --nanoclaw`)
   and an existing NanoClaw install is kept alongside native on the default
   setup path. Subscription credentials continue to be leased only through the
   Credential Proxy. `orchestrator.runtime=auto` prefers the built-in runtime
   when a built-in-capable API-key, custom, or local account exists, and retains
   NanoClaw as fallback where it does not (including subscription-only installs).
   *Progress:* multi-arch
   `argus-worker-agent` images are published by `.github/workflows/release.yaml` and
   pulled by the launcher (§3.2); the `argus-worker` wheelhouses and the venv install
   (§3.1) are built and attached to every tagged release by the release `finalize`
   job. Whether a worker venv has been installed from a published wheelhouse, rather
   than a source checkout, is not recorded.
   Make `argus-worker` +
   Credential Proxy + `builtin` orchestrator the default for one release cycle,
   provide `argus worker migrate`, and emit
   deprecation notices for remaining `nanoclaw` pools (built, 3.5). Copilot gets its own
   notice: the dashboard Accounts view, `GET /api/accounts`, and the
   `execution.chains` validator flag every `copilot` account and chain entry as
   ending with NanoClaw, and `copilot-accounts.spec.md` moves to `deferred`.
7. **Phase 6 (Complete Removal):** Delete `integrations/nanoclaw/`,
   `deploy/nanoclaw-host/`, `fleet/onecli_cleanup.py`, `RuntimeKind.NANOCLAW`,
   `NanoclawOptions`, `ARGUS_NANOCLAW_*` and `ARGUS_ONECLI_CLEANUP_*` settings,
   and legacy CI/release jobs. Apply a non-destructive SQLite migration
   (`0108_retire_nanoclaw.sql`) that preserves all historical `tasks`,
   `instances`, `events`, and `model_executions` rows, archives/zeroes legacy
   `nanoclaw` pools, converts any `nanoclaw` orchestrator pool to `builtin`, and
   normalizes stored `execution.chains` / `review.chains` `"runtime": "nanoclaw"`
   entries to `"worker"`. `copilot` accounts stay stored (encrypted, listed,
   deletable) but are never leased, and `copilot` chain entries are skipped
   with a visible reason, so re-adding the engine later needs no re-import.
   `argus worker remove --purge` retains cleanup of leftover `argus-onecli*`
   containers and volumes from older installs.
   *Completed (2026-12-16, Phase 6 tasks 1/4–4/4):*
   - **1/4 (PR #759, `v0.40.0`):** migration `0108_retire_nanoclaw.sql`
     (zeroes and marks retired non-system NanoClaw pools while keeping rows
     readable; converts a NanoClaw system orchestrator pool to
     `builtin`/`inprocess`; normalizes global and per-project
     `execution.chains`, pool `nanoclaw:*` capabilities, and
     `orchestrator.runtime = "nanoclaw"`; preserves all `tasks`, `instances`,
     `events`, and `model_executions` rows; idempotent on re-run), Copilot
     never-lease (`NEVER_LEASED_PROVIDERS`) and `copilot_retired` route skips,
     and self-contained `purge_onecli_leftovers` in `deploy/argus`.
   - **2/4 (PR #761, `v0.41.0`):** deleted `integrations/nanoclaw/`,
     `deploy/nanoclaw-host/`, `RuntimeKind.NANOCLAW`, `NanoclawOptions`,
     `ARGUS_NANOCLAW_*`, and NanoClaw fleet, orchestrator, dashboard, launcher,
     CI, and release paths, keeping loader tolerance, Copilot account
     storage/notice, and `argus worker remove --purge`.
   - **3/4 (PR #766):** deleted `apps/api/src/argus_api/fleet/onecli_cleanup.py`,
     `ARGUS_ONECLI_CLEANUP_*`, and `argus_core.fleet.onecli_url_ok`, keeping
     self-contained `argus worker remove --purge` cleanup, and marked
     [onecli-cleanup.spec.md](onecli-cleanup.spec.md) `superseded`.
   - **4/4:** closed `native-worker.spec.md`,
     [credential-proxy.spec.md](credential-proxy.spec.md), and the remaining §6
     specs with honest verification boundaries.
   *Owner waiver (2026-12-15, Pedro):* the Phase 6 start condition (one release
   cycle after the default flip, item 6) is waived by the owner on 2026-12-15.
   The default flip shipped in v0.37.0 (#743); v0.39.0 is the current release;
   a full release cycle did not elapse, and the Phase 4 50-task live run did not
   happen. This is a waiver only, not a "Release cycle completed" record and not
   evidence of parity. It does not waive the non-destructive migration, the
   history-preservation requirements above, or the per-task owner approval of
   each Phase 6 task, and the phase-6 tasks still require a reviewed PR.

## 3.7 Phase 4 decisions (2026-12-09)

1. **Packaging.** Releases ship `argus-worker` as a bundled `uv` virtualenv
   built from the release wheelhouse (3.1), not a single-file binary. The Phase 4
   `uv tool install ./apps/worker` from a checkout remains the fallback for
   source/dev installs.
2. **Host-side supervision & multi-worker scaling.** Initial setup stays
   host-launcher-only (`argus worker setup`), and a host-side supervisor
   (`argus-worker supervisor`) reconciles `0..N` child `argus-worker` processes
   against the `native` pool's `desired_replicas` and managed `instances` rows
   ([host worker supervisor](host-worker-supervisor.spec.md)), enabling
   Dashboard/MCP/CLI scaling without mounting `/var/run/docker.sock` into the
   API container. `argus worker remove` stops the supervisor and all child
   workers; deleting the pool removes its definition once all instances are
   terminated.
3. **Dogfooding order.** Phase 4 dogfooding starts with Claude and Codex in
   Mode A once tasks A and B have merged; Mode B proceeds in parallel (3.6,
   item 5).
4. **Cursor.** Cursor `api_key` accounts lease to native workers: the
   resolver exchanges the key ([credential proxy](credential-proxy.spec.md) §3.4).
5. **Container lifetime.** One container per attempt by default; `keep_alive`
   only decides whether the worker claims another task. Revisit after measuring
   during dogfooding.

## 3.8 Owner decisions (continued; Dec 9, 2026, decided by Pedro)

Proxy-side decisions 1–8 are in [credential proxy](credential-proxy.spec.md) Open items.

11. **`delivery.pr_body_refs_only`.** The project setting defaults to `false` and
    is enforced when a PR is opened. Pedro or the operator may turn it on for Argus
    after merge in a separate task; do not implement here.
12. **Phase 4 gate and release-cycle wording.** Pedro (or the PR he merges) writes
    the dated Phase 4 parity gate and release-cycle lines in this spec; this task
    does not add either line.
13. **`input.delivery.deny_merge`.** Not used by default on tasks; Pedro has not
    decided otherwise.

## 3.9 Native Codex sandbox wiring (2026-12-11)

The worker enables the Codex bwrap profile only when `ARGUS_WORKER_CODEX_BWRAP=1`
(`apps/worker/src/argus_worker/config.py`, `runner.py`), and the launcher is what
sets it:

1. `prepare_native_workers` (`deploy/argus`) extracts
   `/usr/local/lib/argus/argus-codex-worker.seccomp.json` from the release's
   `argus-worker-agent` image into
   `$ARGUS_DATA_HOME/security/<version>/argus-codex-worker.seccomp.json`, and
   `native_worker_start` resolves that versioned file. The path is never
   hardcoded or repository-relative.
2. It validates the file: readable, a JSON object, non-empty `syscalls`, and a
   denying `defaultAction`. Only then does the generated `worker-supervisor.env` (mode 0600)
   gain `ARGUS_WORKER_CODEX_BWRAP='1'` and `ARGUS_WORKER_SECCOMP='<absolute path>'`,
   after the unchanged keys.
3. **Fail closed.** When the file is missing or invalid, neither variable is written,
   so the worker keeps refusing Codex (`env_guard_missing`). The reason is printed at
   start, kept in `$ARGUS_HOME/worker.codex-refusal`, and shown by
   `argus worker status` (`Codex sandbox: refused (...)`) and noted in the
   `argus worker setup` explanation. There is no fallback that weakens the guard.
4. Claude, the Credential Proxy, pool config, execution chains and the command guard
   are unchanged; a Claude-only `worker-supervisor.env` has exactly its previous keys.

The AppArmor profile (`argus-codex-worker`) is loaded by the operator, never by the
launcher ([Codex sandbox profile](codex-sandbox-profile.spec.md)).

Verified: `scripts/test_launcher.py` builds `worker-supervisor.env` against a fake Docker
with a valid, missing and several invalid seccomp files. Not verified: a live Codex session.
`packages/worker-tools/security/scripts/native-codex-proof.sh` reads that file and prints the
`docker run` flags and expected enforcement labels (`--run` executes a disposable probe;
exit 3 means blocked). It is tested only against a fake Docker; an operator runs it on a
host that has the profile loaded ([runbook](../../packages/worker-tools/security/RUNBOOK.md)).

# 4. Open Questions

- **Open: model API redirects outside the Claude harness.** The pin in 3.1 covers the
  Claude Code process the worker starts. A `claude` executor started by `argus-delegate`
  loads the same repository settings without it, and other engines were not probed.
- **Decided Dec 9, 2026 (Pedro): Docker Desktop.** `argus worker setup --native`
  remains refused until `host.docker.internal:10256` is verified on Docker Desktop
  ([credential proxy](credential-proxy.spec.md) §3.4). On Linux Engine,
  `ARGUS_CREDENTIAL_PROXY_ADVERTISE` uses the bridge IP; task containers need no
  host-gateway alias for the proxy (`sessions/bridge.py` still adds host-gateway
  only for local leases naming `host.docker.internal`).
- **Decided Dec 9, 2026 (Pedro): Worker pool policy settings.** No
  `ARGUS_WORKER_*` pool allowlists; Credential Proxy readiness and
  `argus worker setup --native` are enough (Phase 3a added none).
- **Decided Dec 24, 2026: operator preserve on a launcher install.** The API container runs
  with the launcher user's uid ([launcher](launcher.spec.md) 3.12). A host-side helper was
  rejected: archives are `0700`, so the API could still not list or expire them.

# 5. Constraints

- **[Single node](single-node.spec.md):** Zero new required external services.
  Retiring OneCLI 1.42 removes PostgreSQL 18 completely from the local-worker
  stack, bringing the entire install (control plane + worker) under single-node
  principles.
- **Database writes:** All control-plane writes remain inside `Database.write()`
  using `tx.now`, with zero network or Docker calls inside a write transaction.
- **Security parity:** Every invariant in
  [security hardening](security-hardening.spec.md),
  [command guard](command-guard.spec.md),
  [codex sandbox profile](codex-sandbox-profile.spec.md), and
  [prompt-data isolation](prompt-data-isolation.spec.md) must hold on
  `argus-worker` before Phase 5.
- **Tool-token cost:** Any Phase 3 or Phase 6 change to MCP fleet/task tool
  schemas must report `make tool-tokens` before/after in its PR description.
- **English only & path gate:** All new packages (`apps/worker/`,
  `packages/worker-tools/`, `deploy/worker-agent/`) must be registered in
  `scripts/path_policy.json` in the same PR that creates them.

# 6. Implementation Consequences

- **New workspace members and directories (Phases 1–3):**
  - `packages/worker-tools/` — Argus-owned in-container helpers, delegate,
    hooks, and security profiles.
  - `deploy/worker-agent/Dockerfile` — standalone worker agent image.
  - `apps/worker/` — Python 3.12 host-native worker supervisor (`uv` workspace
    member, `ruff`, `ty`, `pytest`).
  - `apps/api/src/argus_api/proxy/` — Argus Credential Proxy
    ([credential proxy](credential-proxy.spec.md)).
- **Updated surfaces (Phases 3–6):**
  - `packages/core/src/argus_core/{fleet.py,execution_chains.py}`
  - `apps/api/src/argus_api/{config.py,main.py,onboarding.py,orchestrator.py}`,
    `fleet/`, `engines/`, `runtime/service.py`, `tasks/`, `mcp_tools/`
  - `apps/dashboard/src/{pools.ts,guided.ts,catalogFixture.ts,views/PoolEditor.tsx,views/Onboarding.tsx,views/TaskWorkspacePreservations.tsx}`
  - `deploy/argus`, `.github/workflows/{quality.yaml,release.yaml}`, `Makefile`,
    `scripts/{path_policy.json,check_tests.py}`
  - New SQLite migration `apps/api/src/argus_api/db/migrations/0108_retire_nanoclaw.sql`
    (Phase 6)
- **Removed surfaces (Phase 6):**
  - `integrations/nanoclaw/` (342 files, ~105k LOC)
  - `deploy/nanoclaw-host/`
  - `apps/api/src/argus_api/fleet/onecli_cleanup.py`
  - `docs/specs/onecli-cleanup.spec.md` marked `superseded` by
    [credential proxy](credential-proxy.spec.md).
- **Specs updated across Phases 3–6:**
  `worker-lifecycle.spec.md`, `worker-launch.spec.md`, `local-workers.spec.md`,
  `engines.spec.md`, `execution-chains.spec.md`, `internal-orchestrator.spec.md`,
  `builtin-orchestrator.spec.md`, `workspace-cleanup.spec.md`,
  `task-workspace-recovery.spec.md`, `task-inputs.spec.md`,
  `security-hardening.spec.md`, `account-selection.spec.md`, `onboarding.spec.md`,
  `pool-editor.spec.md`, `releases.spec.md`, `copilot-accounts.spec.md`.

## 3.10 Structured completion: checklist and data (2026-12-11, 2026-12-23)

The claim carries `acceptance_enabled` (effective `review.acceptance`; false from a
server that predates it). With acceptance listed and enabled, the native prompt states the
checklist contract: the final reply ends with
`{"summary", "checklist": [{id, status, evidence}]}`, one entry per acceptance id.
The worker reads a checklist only from a JSON object in the final text whose
`checklist` array validates; prose or malformed JSON is no checklist and never
satisfies an item. When acceptance is on, the claim holds a structured checklist
with open items and the completion carries none, the session sends one guidance turn
per attempt naming the open ids and the exact JSON form; the next completion goes
through unchanged. An engine without sessions (Muse, Cursor) also gets the task and its
last output with it, as with any message that starts a turn. With acceptance off nothing extra runs.

The same object carries the worker's structured output in `data`, for every engine and
with or without a checklist: a no-op marker, a routine's findings, a review verdict,
`review_responses`, a held PR's `head_sha`. The worker takes the last JSON object of the
reply that has a `checklist` array, or a `data` object next to a `summary` string; other
JSON the reply quotes is not a report. A last object with a `question` is a question, not a
completion ([worker questions](worker-questions.spec.md) 3.1). It forwards `data` as written and the server
validates it. An invalid checklist does not discard `data`, and the checklist guidance
turn asks for `data` again, since the new reply replaces the old one. The PR URLs of a
completion are read from the whole reply, not only from its `summary`.

## 3.11 Native Codex guarded commit and delivery bridge (2026-12-12)

On `v0.34.0` (`9712a53d`), native Codex `repository:write` tasks could edit tracked files
in `<workdir>` but failed staging/committing with `.git/index.lock` on a read-only
filesystem:

- **Enforcing layer.** The container mounts `<group_dir>` read-write (`runner.py`), and
  neither `argus-git` nor `command_guard.py` mounts `.git` read-only (`command_guard.py`
  only denies policy overrides such as `core.hooksPath`). The enforcing layer is Codex
  CLI's (`codex-cli 0.162.1`) own `workspace-write` Bubblewrap sandbox, which mounts
  `<workdir>` writable and overlays `<workdir>/.git` (plus `.codex` and `.agents`)
  read-only (`--ro-bind`) while keeping network restricted (`network_access = false`,
  `--unshare-net`). Consequently, in-sandbox `git add`/`git commit` fail on
  `.git/index.lock` and `git fetch` fails on `.git/FETCH_HEAD`.
- **Read-only vs write and initial vs resumed parity.** `CodexEngine`
  (`apps/worker/src/argus_worker/sessions/codex.py`) writes `sandbox_mode` into
  `~/.codex/config.toml` for both API-key and ChatGPT subscription leases and passes it on
  both initial (`-s <mode>`) and resumed (`-c sandbox_mode="<mode>"`) turns:
  - Read-only tasks (without `repository:write`): `sandbox_mode = "read-only"`, no
    `writable_roots`, no `ARGUS_GIT_BRIDGE_DIR`, and no host git bridge.
  - `repository:write` tasks: `sandbox_mode = "workspace-write"` (never
    `danger-full-access`, `network_access` remains `false`, `.git` remains read-only) with
    `[sandbox_workspace_write].writable_roots` limited to the single per-attempt bridge
    directory `<group_dir>/argus-task-git-bridge` (`CodexEngine` fails closed if any
    writable root names `.git` or overlaps the workspace or its parent).
- **Narrowly scoped host git bridge.** `GitBridgeRelay`
  (`apps/worker/src/argus_worker/relays/git_bridge.py`, wired in `hooks.py`) serves four
  host-validated operations (`commit`, `sync`, `publish`, `forge_read`) over
  `<group_dir>/argus-task-git-bridge` using the `SpoolRelay` protocol (`O_NOFOLLOW`,
  single-link regular files, exact `task_id`/`attempt`, SHA-256 verification). Before
  every write operation (`commit`, `sync`, `publish`, capped at 50 per attempt) it
  verifies `repository:write`, the fixed task workspace path (never caller-supplied),
  inert `.git/config`, fixed `core.hooksPath` (`/usr/local/lib/argus/git-hooks`), exact
  task branch `refs/heads/argus/task-<id8>`, host-resolved git identity, prohibited
  attribution trailers (`commit_attribution.py` parity), validated relative staging paths
  (never `.git` or escaping symlinks), and no raw credentials (remote git and PR calls
  route exclusively through the attempt's Credential Proxy). Pre-push checks
  (`scripts/check_paths.py`, `make check-changed`, `gitleaks`, `make secret-scan`, then the
  repository's `.githooks/pre-push`, [task helpers](task-helpers.spec.md) 3.14)
  execute inside the sandboxed container between `sync` and `publish`, never on the host.
  `publish` refuses when the remote task branch moved since `sync`, pushes the verified SHA
  under a lease on that head, and reads the branch back before touching the PR. Upon PR
  creation/update, `GitBridgeRelay` invokes `hooks.py` to post `pr_opened` immediately so
  PR binding happens before CI observation.
- **Mediated CI observation and `pr-ready` (`forge_read`, 2026-12-13).** On `v0.35.0`
  (native Codex task `0a76801d`), bridged `argus-task deliver` opened PR #731 while
  `argus-task wait ci` hit `network_error` and `argus-task pr-ready` failed with `EPERM`
  because only `deliver` used the host bridge and all read commands called in-sandbox
  `createGatewayFetch` inside Codex's network-isolated bwrap/seccomp sandbox (and
  `waiting.json` could not be written to read-only `.git/argus`). `GitBridgeRelay` now
  serves a strictly read-only `forge_read` operation (separate 1000-request per-attempt
  allowance, hardcoded `GET` only, closed allowlist of 11 repo-scoped read paths and typed
  query parameters bound to the attempt's own repository, bounded timeouts/sizes, stripped
  401/403 bodies and non-allowlisted headers, log redirects restricted to signed storage
  hosts, symlink-safe `argus-task-git-responses/` files) routed through the host
  Credential Proxy. `argus-task` (`wait`, `pr-ready`, `ci-digest`) uses `forge_read` with
  a fresh `request_id` per poll whenever `ARGUS_GIT_BRIDGE_DIR` advertises it, falls back
  to `<ARGUS_GIT_BRIDGE_DIR>/waiting.json` (tailed by `TaskSignalsRelay` with the same
  `O_NOFOLLOW` validation) when `.git/argus` is read-only, and API `completion_refresh`
  bypasses cached `PrChecker` snapshots (`fresh=True`) so a `PENDING` read during
  `pr_opened` never blocks `pr_green` completion after CI turns green. Neither bwrap
  `network_access`, `.git` read-only mounts, seccomp/AppArmor, nor read-only task
  restrictions are relaxed. See [task helpers](task-helpers.spec.md) 3.13.
- **Pass record under read-only `.git` (2026-12-13).** On `v0.34.1` a bridged `deliver`
  stopped at `pre_push_failed`: `make check-changed` passed its checks, then appending its
  pass record to `.git/argus-checked-changes` (`git rev-parse --git-path`) raised
  `PermissionError`. The record is a cache read only by `check_changed.py`, so a read-only
  git dir now costs a rerun instead of the gate ([changed-only
  checks](changed-only-checks.spec.md) 3.3). `.git` stays read-only, nothing writes the
  record on the model's behalf, and `deliver`'s own verification is unchanged: the gate
  exits 0 on the exact HEAD with a clean worktree that did not move while it ran.
- **Scripted harness vs actual sandbox coverage & unrelated release-archive failure.**
  `test_mode_a_e2e.py` uses `_LocalExecDocker` with Python CLI shims (not live `bwrap`),
  which is why it did not reproduce the read-only `.git` overlay previously. Separately,
  six `test_mode_a_e2e.py` cases returning `internal_error` in an isolated release archive
  are unrelated to Codex sandboxing: `github-api.mjs` -> `gitea-api.mjs:loadUndici()`
  requires `undici` from `node_modules` or `/usr/local/lib/argus-gitea/package.json`
  (present in the worker-agent image, absent in an extracted release archive without
  `pnpm install`), and `errorPayload()` maps the uncaught `MODULE_NOT_FOUND` to
  `internal_error`.

## 3.12 Delivery toolchain parity and pre-release image gates (2026-12-13)

On `v0.34.2`, native Codex task `0a76801d` committed its patch through the host git bridge
but stopped at `argus-task deliver`'s `gitleaks` probe before push. An audit of effective
project runtimes (not just base images; full inventory in
[the delivery toolchain parity report](../reports/2026-12-13.native-delivery-toolchain-parity.ref.md))
identified four gaps and their ownership boundaries:

1. **Base image (`argus-worker-agent` and `Dockerfile.tools-layer`).** `gitleaks 8.30.1`
   is installed via multi-arch SHA-256-verified `deploy/worker-agent/engines/install-gitleaks.sh`
   because `argus-task deliver` runs `gitleaks version` and `make secret-scan` unconditionally
   for every repository. `probe-worker-tools.sh` verifies `gitleaks 8.30.1` (including a real
   offline `gitleaks git` scan) plus `git`, `make`, `bash`, `python3`, `uv`, `node`, and the
   Argus helpers as `uid=1000` with `--network none` and a fresh `HOME` before release push.
2. **Project runtime layer (`argus_core.runtime` + `apps/worker/src/argus_worker/runtime.py`).**
   `pnpm 10.0.0` is promoted from `gap` to `provision` as an integrity-verified standalone
   install (`/usr/local/lib/pnpm` + `/usr/local/bin/pnpm` wrapper invoking Node 22, unlinking
   any Corepack symlink first) so Argus gets offline, non-interactive `pnpm 10.0.0` without
   bloating unrelated project images. `chromium` is likewise promoted from `base` to
   `provision` (`SCHEMA = 3`), conditionally installing Debian `chromium` (plus fonts and
   `libnss3-tools`) only when `chromium`, `chromium-browser`, and `google-chrome` are all
   absent from `${BASE}` — keeping `argus-worker-agent` and unrelated projects free of
   Chromium layers while preserving NanoClaw's preinstalled browser and keeping `chromium`
   required (never optional, never `--no-sandbox`). `python` recipes set
   `UV_PYTHON_INSTALL_DIR=/home/node/.local/share/uv/python` so `uv python find`
   works offline when native sessions use `HOME=/tmp/argus-home`. Native `argus-worker` now
   prepares and verifies project runtime images (`/runtime/prepare`, `/runtime/used`,
   `/runtime/hold`).
3. **Lockfile bootstrap vs missing tools vs network errors.** Workspace dependencies (`.venv`
   and `node_modules`) remain lockfile-bootstrapped per checkout (`uv sync --frozen --all-packages
   --group dev` and `pnpm install --frozen-lockfile`). `scripts/check_changed.py` reports missing
   step binaries as `MISSING` instead of crashing/deadlocking a worker thread, and
   `argus-task.mjs` fails closed with `pre_push_unavailable` on unusable `gitleaks` probes or
   missing/Corepack-shim runtime binaries while keeping workspace-sync and offline-network
   diagnostics distinct.
   A session with no network to the package index cannot run that bootstrap, so the gate
   fails closed there by design; an operator-declared `pnpm` and, for projects
   that declare ecosystems, the host-prepared dependency layer of
   [dependency cache](dependency-cache.spec.md) 3.6 change that. Everything else
   still fails closed ([finding](../reports/2026-12-17.native-deliver-gate-offline.ref.md)).
4. **CI and release gates.** `.github/workflows/quality.yaml` (`worker-agent` job) builds
   derived Argus project runtimes from `argus-worker-agent:ci` for both the deployed
   declaration (`python 3.13`, `node 22`, `git`, required `chromium`, `gitleaks 8.30.1`)
   and the same declaration plus `pnpm 10.0.0`, running
   `deploy/worker-agent/engines/probe-argus-delivery.sh` offline as `uid=1000` (including
   negative missing-browser and missing-`gitleaks` checks, a repository pre-push hook that
   blocks and then passes a delivery, preinstalled-browser preservation,
   and the isolated sandbox-ON headless Chromium smoke via `deploy/browser-helper/smoke.mjs`).
   The job's images never leave the runner, so it and the probe export them uncompressed;
   `build.sh` itself keeps Docker's default, which the published images use.
   `.github/workflows/release.yaml` gates `argus-worker-agent` pushes per
   architecture on `probe-worker-tools.sh` (enforced by
   `scripts/test_release_workflow.py`; `argus-nanoclaw-agent` was removed in
   Phase 6).

## 3.13 Response tasks: gates and patch hand-off (2026-12-17)

Four read-only `response` tasks on v0.41.0 ended with unrun tests and an unpublished diff.
Reproduced on v0.42.0 inside a native task container:

- **Read-only uv Python directory.** The container root is read-only (`runner.py`; only `/tmp`
  and the workspace mount are writable) and the project runtime image pins
  `UV_PYTHON_INSTALL_DIR=/home/node/.local/share/uv/python` on that root (3.10 item 2). Any
  `uv` call that falls through to a Python install (`uv python install 3.12`,
  `uv venv --python 3.12`, `uv sync` for a version the image lacks) tries a temporary file
  there: `Could not create temporary file ... Read-only file system (os error 30)`. This is the
  same for tasks with and without `repository:write`; Codex adds nothing for `/home/node`.
  `base_env` now sets `UV_CACHE_DIR` to the attempt's own cache (the disk-backed session scratch,
  dependency-cache 3.9; the task-scoped `HOME` tmpfs without one) and `UV_PYTHON_DOWNLOADS=never`,
  so the image's pinned interpreters are still found offline and a missing one is a clean "no
  interpreter found" error, never an EROFS or a download attempt. Packages are not installable
  without network: the sanctioned paths are the per-attempt wheelhouse of the dependency cache
  (`ARGUS_DEP_CACHE_DIR`, `UV_FIND_LINKS`) and, for a declared ecosystem, its host-prepared
  cache (`UV_CACHE_DIR` at the attempt's private copy, `UV_OFFLINE=1`, `UV_FROZEN=true`;
  dependency-cache 3.6). A session is not network-less: with the credential proxy on it has
  `HTTPS_PROXY`, and a package host outside the lease's credential hosts is an opaque CONNECT
  tunnel with the upstream's real certificate (credential-proxy §3.3). `SSL_CERT_FILE` holds
  only the proxy CA, which uv reads as its entire trust store, so `base_env` also sets
  `SSL_CERT_DIR=/etc/ssl/certs` (read in addition; verification stays on) and uv trusts both.
  `UV_NATIVE_TLS` / `UV_SYSTEM_CERTS` do not help while `SSL_CERT_FILE` is set. With no
  declared ecosystem the install is a cold download through that tunnel; an undeclared
  ecosystem that cannot reach the index must still be reported as an environment finding.
- **No patch hand-off.** `argus-task attach` looked for its bridge in `/workspace/agent`, which
  the native worker does not have. `container_env` now sets `ARGUS_TASK_BRIDGE_DIR` and
  `ARGUS_TASK_ATTACH_ROOTS`, `attach --diff` stores `git diff --binary <ref>` with a receipt
  ([task helpers 3.10](task-helpers.spec.md)), and the prompt of a task without
  `repository:write` explains it. A worker reply is its completion; there is no `send_file` tool.
- **Codex response tasks stay `read-only` (accepted limitation).** That sandbox has no writable
  root, so such a task cannot write the attach spool or a uv cache: it answers in its reply,
  and a chain entry for another harness serves work that needs either. Codex ignores
  `writable_roots` in `read-only` mode, and `workspace-write` with roots for the spool and the
  cache makes the whole checkout writable too (both measured on 2026-12-24 with `codex sandbox`
  0.162.1), which gives up the guarantee a task without `repository:write` is there for.

## 3.14 Declared harness capabilities (2026-12-23)

The server gives a worker an execution-chain entry only when the worker's claim names
every capability of that entry (`execution_routes.reserve`; otherwise the skip is
`worker_capability_missing`). The claim and the registration carry the worker's own list:
pool `capabilities` are not read by a native worker.

- **What was wrong.** Phase 4 fixed that list to Claude and Codex
  (`config.EXECUTION_CAPABILITIES`), the two harnesses it dogfooded in Mode A. Mode B
  added the Agy and Muse adapters, image installs, proxy scopes and
  `runtime_providers`, but nothing extended the list, so a chain entry for `agy` or
  `muse` was skipped by every native worker. Tasks without a chain could reach both
  adapters, since those are selected by provider and not by capability.
- **Fixed part.** `execution-chains-v1`, `worker:harness:claude:anthropic` and
  `worker:harness:codex:openai` are always declared, as before.
- **Proven part** (`harness_probe.py`, run by `cli.serve` before registration).
  `worker:harness:agy:google`, `worker:harness:muse:muse`, `worker:harness:claude:local`
  and `worker:harness:claude:custom` are declared only when the CLI passes a probe in a
  throwaway container of `ARGUS_AGENT_IMAGE`: the read-only root, dropped capabilities,
  seccomp and AppArmor profiles and limits of a task container,
  `--network none`, `--pull never`, no mount, no credential and no proxy URL.
  - Agy: `agy --version` exits 0. Agy runs commands without a sandbox of its own.
  - Muse: `muse_shell_probe.py` starts `muse exec` with the session's own arguments
    (`sessions/muse.py` `exec_argv`) against a loopback stand-in for the Meta API that asks
    for one `ls`, and passes only when the command's output comes back. An executable that
    starts is not enough: a harness that cannot run `git` or `argus-task` fails every task
    it is given.
  - Claude on a local or custom endpoint: `shell_probe.py` starts `claude -p`
    with the session's own arguments (`sessions/claude.py` `base_argv`) against a loopback
    model that asks for one `ls`, and passes only when the command's output comes back.
    `local` answers the Messages API directly. `custom` answers chat completions behind
    the real bridge, started with the session's launch script, so it also proves that Node
    and `anthropic-openai-bridge.mjs` work in the image. A worker whose engines directory
    has no bridge file leaves out `custom` only.
- **Fail closed.** No executable, no local image, no Docker, a refused launch or a timeout
  leaves the capability out with one `harness not declared: <id>: <reason>` warning. The
  worker still registers and serves Claude and Codex. The probes run at worker start, so a
  new image or profile needs a restart.
- **Remembered answers** (`probe_cache.py`). The workers of one host share
  `harness-probes.json` (mode 600) in `ARGUS_PROXY_CA_DIR`, so a restart or another slot does
  not repeat the probes, and workers that start together take turns on a lock: the first one
  probes. An answer belongs to the image id, the content of the seccomp profile, the AppArmor
  profile's name, the container limits, the probe's whole command (its script, the CLI's
  arguments, the bridge source from the engines directory), the worker version and the host's
  boot. A change in any of them probes again.
  - A pass holds until then. A failure is kept for one hour, so a repaired host recovers on a
    later restart. A timeout or a container that Docker did not start is not kept at all.
  - An unreadable file, an unusable lock or an image id Docker does not give means probing as
    if there were no file.
  - An AppArmor profile reloaded under the same name without a reboot is not noticed: delete
    the file, then restart the workers.
- **Not proven by a capability:** an account, its login, the model or quota, or that a
  local endpoint's address (the `host.docker.internal` forwarder included) is reachable.
  The server decides the account side per lease, and a disabled account stays unleased
  (`engine_account_unavailable`). Executors have their own ids (3.15).
- **A CLI that is not in the container**, for any harness, ends the turn as `not_installed`
  (exit 126 or 127 with no engine event); the chain cursor moves to the next entry and the task blocks
  for a person, as for any other non-quota route failure.

**Muse is not declared today.** Measured on 2026-12-23 with Muse Code 1.4.25 inside a live
native task container: every shell command fails before it starts. With the
default sandbox network mode Muse cannot create `/var/tmp/mc-net-*` on the read-only root;
with `--sandbox-network restricted` or `enabled`, its Bubblewrap gets `Can't mount proc on
/newroot/proc: Permission denied` from the container profile. File reads and writes and
the proxied model call work. It stays that way: both ways around it loosen a sandbox. A Muse
release or a container change that makes the command run passes the probe, and the capability
appears with no further change. The decision is in
[Muse accounts](muse-accounts.spec.md) §3 "Native harness".

**After a release** (owner steps; they use live accounts):

1. Upgrade the worker and read its start log: one `harness declared` or `harness not
   declared` line for each of the four ids.
2. `GET /api/agents`: the live worker's `capabilities` agree with the log.
3. `GET /api/tasks/{id}/route` of a waiting task: `worker_capability_missing` is gone for
   the `agy` entry. A remaining skip names the next cause, such as
   `engine_account_unavailable`.
4. Run one small task on an `agy` entry with an enabled Google subscription account and
   check its result and `account_usage` row.

## 3.15 Delegation to a paired executor (2026-12-24)

A task has a named executor when its chain entry is `paired` or it carries an
`executor_model` pin. The harness then reaches the second account only through
`argus-delegate <executor>`:

- **Lease.** The executor's variables go to one mode-600 file,
  `ARGUS_EXECUTOR_ENV_FILE`: `{"executor": "<adapter>", "env": {...}}`. They never enter
  the harness's env, where a local executor's `ANTHROPIC_BASE_URL` would replace the
  harness's own. `argus-delegate` reads the file, drops the harness's Claude endpoint,
  credential and account settings, and applies the variables to the executor only. A lease written for another
  executor does not count. The file is rewritten when a lease changes.
- **Claude as executor** uses the base URL of its own lease, so the redirect guard
  ([local harness](local-harness.spec.md)) does not apply to it. Without a lease file the
  guard is unchanged, and `argus-delegate claude` is still refused on a local harness.
- **Paths.** The container env sets `ARGUS_DELEGATE_ROOTS` (the instance directory),
  `ARGUS_MODEL_POLICY_FILE` (the frozen policy; the relay files go beside it) and
  `ARGUS_TASK_INTEGRATIONS_ROOT`. The last keeps a non-Claude executor refused when the
  attempt has a kubeconfig ([integrations](integrations.spec.md) 3.6). A missing policy file
  ends the delegate with `model_policy_invalid`; it never falls back to the image defaults.
- **Prompt.** Only a task with a named executor is told to delegate, with the exact
  command. When the delegate reports `blocked`, it does not do the work itself: it asks for
  assistance and names the executor (an independent review ends and says what blocked it). An executor
  account that merely came with the lease leaves the prompt unchanged.
- **Not from a Codex or Muse harness.** Each runs shell commands in its own sandbox. Codex's
  has no network by design ([Codex sandbox profile](codex-sandbox-profile.spec.md)), so an
  executor started there cannot reach its model (measured on 2026-12-24 with
  `codex sandbox`: `Couldn't connect to server`), and Muse cannot run a command at all (3.14).
  Neither is told to delegate: it does the work itself and an executor pin has no effect.

`test_paired.py` runs the real `argus-delegate` against the worker's own wiring for each
executor (`claude`, `codex`, `agent`, `agy`, `muse`, `opencode`, `dsh`), as a chain entry
and as a pin, with a stand-in CLI. It does not show that a real CLI works in the image.

**Declared executors** (`harness_probe.py`, run with the harness probes of 3.14, three
containers at a time, under the same profile and failing closed the same way, with
`executor declared` or `executor not declared` in the log):

- `claude:anthropic`, `codex:openai`, `opencode:custom`, `opencode:local`:
  `shell_probe.py` runs `argus-delegate <executor>` on a lease wired as a task's, whose
  endpoint is a loopback model that asks for one `ls`. It passes only when the command's
  output comes back, so it covers the delegate, the CLI and the CLI's own sandbox.
- `dsh:custom`, `dsh:local`: the same shell probe, only on a worker with
  `ARGUS_DSH_ENABLED=true`. The default image has no `dsh`; build it with the same flag.
- `muse:muse`: an `argus-delegate` that starts, once the harness probe of 3.14 passed; Muse
  itself is not run a second time. Not declared today, for the reason given there.
- `agent:cursor`, `agy:google`: the CLI and `argus-delegate` start. Neither has a sandbox of
  its own or accepts another endpoint.

**Pairs.** A capability covers one side. The server therefore skips a paired entry with a
Codex or Muse harness as `harness_cannot_delegate`, whatever the worker declares
(`execution_chains.harness_cannot_delegate`), and review routing leaves it out. The entry can
still be saved.

After a release, the first start log is the proof for the real image. Every declared pair is
claimed from then on, so check the paired entries in `execution.chains` before upgrading.

## Verification boundary

- Commands:
  - `make check` (`ruff`, `ty`, `biome`, `tsc`, `pytest`, `pnpm test`,
    `validate_docs.py`, `check_specs.py`, `check_paths.py --all`,
    `validate_language.py`, `check_tests.py --strict`, `openapi-check`)
  - `make credential-isolation ARGS=--self-test` (and `--image argus-worker-agent:ci`
    in CI `worker-agent`)
  - `deploy/worker-agent/build.sh` + `probe-worker-tools.sh` +
    `probe-argus-delivery.sh` (CI `worker-agent` job)
  - `make integrations-acceptance`
- Verified:
  - Unit, integration, and CI verification across `packages/core`, `apps/api`,
    `apps/worker`, `apps/dashboard`, `packages/worker-tools`, and `scripts/`
    (including launcher seccomp extraction, wheelhouse venv swap, `worker
    remove --purge`, and migration `0108_retire_nanoclaw.sql` + pre-migration
    loader tolerance).
  - `worker-agent` CI job: builds `deploy/worker-agent/Dockerfile` as
    `argus-worker-agent:ci` (command guard, commit attribution, managed
    settings, required binaries, each CLI's `--version`), runs
    `probe-worker-tools.sh`, `claude_project_settings.py`,
    `make credential-isolation ARGS="--self-test --image argus-worker-agent:ci"`,
    and `probe-argus-delivery.sh --from-base argus-worker-agent:ci`.
  - Engine adapters (`apps/worker/tests`): env/mount wiring (opaque proxy
    tokens/sentinels only), command arguments, guard/sandbox/hook-trust
    enforcement, Copilot refusal, `dsh` gating, and quota/auth/usage parity
    against `packages/worker-tools/fixtures/`.
  - Task checkout and delivery (`test_native_checkout.py`, `test_mode_a_e2e.py`,
    `test_mode_b_e2e.py`, `test_relays_git_bridge.py`,
    `test_relays_task_signals.py`, `sessions/test_codex.py`,
    `test_delivery_projection_refresh.py`): real host git, real Credential
    Proxy, Landlock + seccomp guarded Codex commit/deliver/mediated `forge_read`,
    and pinned `codex-cli 0.162.1` `app-server` hook-trust preservation against
    local fake upstreams/forges.
  - Declared harnesses (3.14): `test_harness_routes.py` runs `cli.serve` with shim CLIs
    against the real API and Credential Proxy, from the probe to the provider request.
    By hand on 2026-12-23, offline, with the image's real CLIs: `agy` 1.6.1 (API-key
    wiring) completed a turn through the proxy and ran a shell command; `muse` 1.4.25
    completed a turn with login wiring, and its probe failed as described and passed
    with Muse's sandbox off (a control run only).
  - The `dsh` executor probe (3.15): by hand on 2026-12-24, without a network, the real
    `dsh` 0.2.2-alpha.3 behind the real `argus-delegate` passed it on both providers, and a
    `dsh` that only exits 0 failed it. Not run inside an agent image built with `dsh`.
  - Repository settings (3.1): all eight cases of `claude_project_settings.py`
    pass offline with Claude Code 2.1.341 inside `argus-worker-agent`.
  - Live deployment smoke: upgraded the live single-node install to `v0.40.0`
    (`0108_retire_nanoclaw.sql` applied, `native-worker` active, legacy
    NanoClaw containers removed, owner smoke test passed) and `v0.41.0`
    (NanoClaw removed).
- Not verified:
  - An Agy or Muse chain entry on a deployed worker with a real subscription account:
    login acceptance, the configured model ids and quota. The probe under Docker itself
    (its flags are asserted, its command was run inside a task container). Agy's OAuth
    route with the real CLI beyond the hosts and paths in
    [credential proxy](credential-proxy.spec.md) §4.
  - The 50-task Phase 4 live parity run and full release cycle were explicitly
    waived by the owner on 2026-12-15 (3.6 item 7); this spec does not claim
    either occurred.
  - Full live-provider parity across every engine (`cursor`, `agy`, `muse`,
    `opencode`, `codex`, `claude`) against real external provider endpoints.
  - Live Bubblewrap mount enforcement under `argus-codex-worker` AppArmor +
    seccomp on a Docker host with the profile loaded (`native-codex-proof.sh --run`).
  - Docker Desktop (`host.docker.internal:10256`) proxy addressing (remains
    explicitly refused).
