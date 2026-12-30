---
status: implemented
created: 2026-11-03
updated: 2026-12-30
---

# Local workers

# 1. Purpose and Scope

A [launcher](launcher.spec.md) install runs Argus in two commands, and every
install needs workers to run tasks. This spec defines how `deploy/argus` sets
up, upgrades, inspects, and removes the local host-native worker
(`argus-worker`, [native worker](native-worker.spec.md)) together with Argus's
in-process [Credential Proxy](credential-proxy.spec.md).

The first `argus up` offers to set up workers (3.6), and the same steps are
commands of their own:

```bash
argus worker setup [-y]        # pull argus-worker-agent, install worker venv, enable Credential Proxy, start argus-worker
argus worker status            # image, venv, workspaces/checkpoints/recovery, proxy, Codex sandbox, worker PID
argus worker migrate           # no-op (NanoClaw is removed; prints pointer to setup and remove --purge)
argus worker remove [--purge]  # stop argus-worker and disable workers (--purge also removes data and leftover argus-onecli*)
```

`--native` is still accepted as a no-op alias on `argus worker setup`;
`--nanoclaw` and `--keep-nanoclaw` are removed. Every release publishes
`ghcr.io/<owner>/argus-worker-agent:vX.Y.Z` and the per-architecture
`argus-worker` wheelhouses, and `argus update` keeps them at the same version
as Argus.

# 2. Non-Goals

- No change to Argus's single-node dependencies ([single-node](single-node.spec.md)).
  Argus stays one process and one SQLite file; there is no OneCLI gateway, no
  PostgreSQL container, and no Docker socket mounted into any container.
- No remote Docker hosts or Kubernetes: `worker setup` prepares this machine.
- No Docker Desktop support for the native Credential Proxy yet: setup refuses
  Docker Desktop until a single advertise address works for both the host
  worker and task containers ([credential proxy](credential-proxy.spec.md) §3.4).
- No API, MCP, or dashboard launch of `worker` pools: `argus worker setup` is
  the only way a native worker starts (`409 worker_launch_host_only`;
  [worker launch](worker-launch.spec.md)). The API, MCP, and dashboard show
  status and offer pool deletion only; `argus worker remove` stops the host
  process.

# 3. Decisions Made

## 3.1 Release artifacts per version

Each release publishes (and makes the GitHub release public only after every
artifact is verified for both architectures, [releases](releases.spec.md) 3.9):

- `ghcr.io/<owner>/argus-worker-agent:vX.Y.Z`: multi-arch (`linux/amd64`,
  `linux/arm64`) standalone task-container image built from
  `deploy/worker-agent/Dockerfile` and probed offline as `uid=1000`
  (`probe-worker-tools.sh`).
- `argus-worker-wheelhouse-vX.Y.Z-{amd64,arm64}.tar.gz` and `.sha256` attached
  to the GitHub release: `argus-worker`, `argus-core`, and all locked
  third-party wheels for offline installation into `$ARGUS_HOME/worker-venv`
  via `uv`.

`argus worker setup` uses an `argus-worker-agent` image already present on the
host (so a local `deploy/worker-agent/build.sh` build wins), otherwise pulls
the release tag and refuses (and removes) an image whose
`org.opencontainers.image.version` label does not match `ARGUS_VERSION`. For
source checkouts with no published wheelhouse, `argus-worker` on `PATH`
(installed with `uv tool install ./apps/worker`) remains the fallback; a bad
checksum or a venv version mismatch never falls back.

## 3.2 Host directories and Codex seccomp profile

`setup` creates the host directories under `$ARGUS_DATA_HOME` (default
`${XDG_DATA_HOME:-~/.local/share}/argus`), owned by the host user:

- `$ARGUS_DATA_HOME/workspaces`: `worker.workspaces_root` (no 56-character
  path limit).
- `$ARGUS_DATA_HOME/checkpoints` (mode `0700`): `worker.checkpoint_dir`
  (`argus-worker` refuses a checkpoint directory readable by other users).
- `$ARGUS_DATA_HOME/workspace-recovery`: `worker.workspace_recovery_dir`, also
  bind-mounted into the Argus API container at the same path.
- `$ARGUS_DATA_HOME/security/<version>/argus-codex-worker.seccomp.json`:
  extracted directly from `argus-worker-agent` at
  `/usr/local/lib/argus/argus-codex-worker.seccomp.json` (no NanoClaw checkout
  extraction).

Before starting `argus-worker`, `native_worker_start` validates the extracted
seccomp file (readable JSON object, non-empty `syscalls`, denying
`defaultAction`). Only when it validates does `$ARGUS_HOME/worker-supervisor.env` (mode
`0600`) include `ARGUS_WORKER_CODEX_BWRAP='1'` and
`ARGUS_WORKER_SECCOMP='<absolute path>'`. When missing or invalid, neither
variable is written so Codex stays refused fail-closed (`env_guard_missing`),
and the refusal reason is recorded in `$ARGUS_HOME/worker.codex-refusal` and
shown by `argus worker status` ([native worker](native-worker.spec.md) 3.9).

## 3.3 What `setup` changes in Argus and on the host

`setup` asks for confirmation first (`-y` / `--yes` skips it), prepares the
agent image, worker venv, seccomp profile, and host directories before stopping
anything, then:

- Stops any existing `argus-worker` process and tears down any leftover
  launcher-created OneCLI gateway containers/network from older installs.
- Sets `ARGUS_DOCKER=1`, `ARGUS_WORKERS=1`, and `ARGUS_WORKER_MODE=native` in
  the launcher config and restarts Argus with:
  - `ARGUS_CREDENTIAL_PROXY_PORT=10256` (bound on the API container's own
    address, resolved by `deploy/entrypoint.sh`),
  - `ARGUS_CREDENTIAL_PROXY_ADVERTISE=<bridge_ip()>:10256`, published on
    `127.0.0.1` and the Docker bridge address only,
  - the `workspace-recovery` bind mount at its own path.
- Registers the `native` pool (`RuntimeKind.WORKER`, `WorkerOptions`,
  `desired_replicas: 0`) via `PUT /api/pools/native` and starts `argus-worker`
  on the host (logging to `$ARGUS_HOME/worker.log`, PID in
  `$ARGUS_HOME/worker.pid`).

`up --no-docker` is refused while workers are set up. No OneCLI gateway or
PostgreSQL container is ever started.

## 3.4 Updates, migration no-op, and the way back

- A GitHub release that `install.sh` or `up` selects as the newest carries both
  `argus-worker-agent` and the `argus-worker` wheelhouses for both
  architectures ([releases](releases.spec.md) 3.9).
- `argus update` and `argus restore` with workers enabled prepare the target
  version's `argus-worker-agent` image, build its new venv beside the old one,
  and extract its seccomp profile **before** stopping Argus; a failure leaves
  the install untouched. Once prepared, the launcher stops `argus-worker`,
  swaps the venv in, restarts Argus, and starts `argus-worker` from the new
  venv.
- `argus worker migrate` (`--apply`, `-y` accepted for CLI compatibility) is a
  no-op: NanoClaw has been removed, so it prints that nothing needs migrating
  and points operators at `argus worker setup` and `argus worker remove --purge`.
- `argus worker remove` stops `argus-worker`, removes any leftover gateway
  containers/network, sets `ARGUS_WORKERS=0`, and restarts Argus without worker
  settings. `--purge` additionally deletes leftover `argus-onecli*` containers,
  volumes (`argus-onecli-data`, `argus-onecli-pg`), and `onecli.env`, old
  `$ARGUS_DATA_HOME/nanoclaw` checkouts, `$ARGUS_DATA_HOME/security`,
  `workspaces/`, `checkpoints/`, `workspace-recovery/`, `worker.env`,
  `worker.pid`, `worker.log`, `worker.codex-refusal`, and
  `$ARGUS_HOME/worker-venv`. Without `--purge`, workspaces and stores stay for
  a later `setup`. Argus's own data volume is never touched.
- `argus worker status` prints the mode (`native`), agent image, worker venv
  version (or `PATH` fallback), workspaces/checkpoints/recovery paths,
  Credential Proxy bind/advertise addresses, Codex sandbox status, and worker
  process state.
- `argus uninstall` removes everything `setup` created, as `remove --purge`
  does plus the pulled images ([launcher](launcher.spec.md) 3.9).

## 3.5 Messages point to the launcher

The launcher sets `ARGUS_LAUNCHER=1` on the Argus container. Readiness reasons
that name launcher-managed settings (`ARGUS_PUBLIC_URL`, native worker setup)
then name the launcher command that fixes them (`argus worker setup` or
`argus up --docker`). Other installs keep the generic messages.

## 3.6 The first `up` offers workers

On the first run ([launcher](launcher.spec.md) 3.8), `up` asks before pulling
or starting worker resources:

- Yes runs the native `setup` steps (3.2–3.3) and starts Argus and
  `argus-worker`. No sets `ARGUS_WORKERS=0` and starts Argus alone.
- `--workers` answers yes and `--no-workers` answers no without asking. Without
  a terminal and without either flag, `up` answers no and prints
  `argus worker setup`, so scripted installs never enable workers silently.
- If a worker step fails, `up` still starts Argus without workers, prints the
  error and `argus worker setup` to retry, and exits non-zero.
- `up --workers` (or `--no-workers`) on a later run is refused and names
  `argus worker setup` (or `remove`): the first run is the only time `up`
  decides it.

# 4. Open Questions

1. Registry cost: keep only the last N releases' `argus-worker-agent` images in
   GHCR, and with which N?
2. Docker Desktop support for native Credential Proxy advertising
   (`host.docker.internal:10256`, [credential proxy](credential-proxy.spec.md)
   §3.4).

# 5. Constraints

- POSIX `sh`, `docker`, `curl`, and `uv` on the host; no Node, pnpm, git,
  OneCLI, or PostgreSQL required on the host.
- No secret in `argus.env` or in Argus's `docker inspect`-visible environment;
  `worker.env` is mode `0600` and holds only the worker's own bootstrap/runtime
  configuration (never provider API keys or forge PATs).
- Image and venv versions move only with `ARGUS_VERSION`; no `latest` in any
  config.

# 6. Implementation Consequences

- `.github/workflows/release.yaml`: builds and publishes multi-arch
  `argus-worker-agent` and per-arch `argus-worker` wheelhouses
  ([releases](releases.spec.md) 1, 3.9).
- `deploy/argus`: `worker setup|status|migrate|remove`, `ARGUS_WORKERS`,
  Credential Proxy port/advertise flags, seccomp extraction from
  `argus-worker-agent`, `worker-venv` install/upgrade/rollback, and
  `purge_onecli_leftovers` on `remove --purge` / `uninstall`.
- `scripts/test_launcher.py`: unit/integration tests against fake `docker` and
  `curl`.

## Verification boundary

- Commands: `uv run pytest scripts/test_launcher.py`; the release workflow on a
  tag; `make check`.
- Verified: launcher logic against fake `docker`, `curl`, and `uv`;
  `argus-worker-agent` builds and probes in CI.
- Not verified: on a clean Linux machine, `argus worker setup`, a live task run
  end to end, `argus update` across two releases with native workers, and
  `argus worker remove --purge` / `argus uninstall` leaving nothing behind.
