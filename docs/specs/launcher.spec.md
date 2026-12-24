---
status: implemented
created: 2026-11-03
updated: 2026-12-24
---

# Launcher

# 1. Purpose and Scope

Running Argus on one machine takes one install line and one command, and
upgrading it takes one command that cannot leave the operator without a working
install. `argus` is a POSIX shell script on the host that wraps `docker`:

```bash
curl -fsSL https://github.com/2Mundos/argus/releases/latest/download/install.sh | sh
argus up            # start (first run: create config, key, volume, offer workers), print the sign-in URL and token
argus up --docker   # same, plus local Docker pools (mounts the Docker socket)
argus update        # back up, upgrade to the newest release, roll back if it does not become ready
argus uninstall     # remove everything the launcher created (--keep-data keeps the data)
```

It covers the single-node install of [single-node](single-node.spec.md): one
container, one named volume, published on loopback. It replaces the multi-line
`docker run`, the token polling loop, the `compose.docker.yaml` environment
detection and the manual age key setup as the documented way to run a release.
The commands:

| Command | Does |
| --- | --- |
| `argus up [--docker\|--no-docker] [--port N] [--age-key FILE] [--version vX.Y.Z] [--workers\|--no-workers] [--no-tray]` | Writes the given options to the config, (re)creates the container from it at the configured version, waits for `/readyz`, prints the URL and, when one was generated, the admin token (3.3), and starts the desktop tray when available (3.10). `--version` and `--workers\|--no-workers` are accepted only on the first run (3.8). |
| `argus update [vX.Y.Z] [-y]` | The only way to change the version of an existing install (3.4). |
| `argus backup` | Writes an online SQLite backup into the volume (3.5) and prints its name. |
| `argus restore <name>` | Stops the container, backs up the current database, restores that backup, starts the version it was taken under (3.5). |
| `argus status` | Version, container state, `/readyz`, config path, the newest backups. |
| `argus tray [--background\|--stop] [--url BASE_URL]` | Manually start or gracefully stop the desktop tray ([desktop tray](tray.spec.md)); normally started automatically by `up`, requires `uv` on the host. With `--url`, monitor a remote Argus instead of the local install. |
| `argus token` · `argus logs [-f]` · `argus down` | Print the admin token · container logs · stop and remove the container (never the volume). |
| `argus unlock` | Removes a stale lock left by a command that died (3.7). |
| `argus worker setup [--count N] [-y]\|scale <N> [--force]\|logs [slot\|supervisor] [-f]\|status\|remove [--purge]` | Workers on this machine: host-supervised `argus-worker` processes with the Credential Proxy ([host worker supervisor](host-worker-supervisor.spec.md)). First `up` offers native setup; `setup --count N` sets the initial count (default `1`), `scale <N> [--force]` scales the `native` pool (draining gracefully with `SIGUSR1` or stopping immediately with `--force`), `logs` tails a worker slot or supervisor log, `status` shows supervisor and per-slot status, and `remove [--purge]` stops the supervisor and all child workers. Mutating subcommands take the lock (3.7). |
| `argus uninstall [--keep-data] [-y]` | Removes the containers, images, volumes, files and launcher this install created, after listing them and asking (3.9). |

# 2. Non-Goals

- No automatic or scheduled upgrades. A release with a migration is one-way
  ([releases](releases.spec.md) 3.3); every upgrade is started by the operator.
- No update check inside the Argus process. The API makes no call to GitHub;
  only `argus update` does, when the operator runs it.
- No replacement for Compose or Kubernetes deployments. `deploy/compose*.yaml`
  stay for building from a clone; the launcher runs published images only.
- No TLS, reverse proxy or exposure beyond loopback (and the Docker bridge
  gateway with `--docker`). Exposing Argus stays the operator's proxy.
- No native Windows server launcher. WSL 2 and macOS (Docker Desktop) are
  supported; `argus tray` in WSL launches the native Windows tray
  ([desktop tray](tray.spec.md)).
- No downgrade command. Going back is `argus restore` of a pre-upgrade backup,
  which runs the image the backup was taken under (3.5).

# 3. Decisions Made

## 3.1 The launcher and release notes ship inside the image

The image carries `/app/bin/argus` (the launcher) and `/app/releases/`
(`docs/releases/*.ref.md`). The launcher therefore always matches its image
version, and the notes for every version are available offline. `install.sh`
resolves the newest tag (3.4), or takes `ARGUS_VERSION=vX.Y.Z` to pin one,
and fetches `deploy/argus` at that tag over HTTPS into `~/.local/bin/argus`
(or `$ARGUS_BIN_DIR`); it installs nothing else. When the fetch fails and
Docker is available, it falls back to pulling that image and copying the
launcher out of it. The only network calls besides the fallback `docker pull`
are the newest-tag lookup and fetching `install.sh` itself. Installing the
launcher needs no Docker and no local install, so a remote-only machine
(`argus tray --url`, [desktop tray](tray.spec.md) 3.4) starts there.

`install.sh` is fetched from the newest release, not from `main`: the release
workflow attaches it to every release as an asset, so
`releases/latest/download/install.sh` is the copy that shipped with the newest
tag. The README's install line uses that URL and names no version; pinning is
an optional note (`ARGUS_VERSION`, `up --version`, `update vX.Y.Z`).

## 3.2 One config file, rewritten by flags

`~/.config/argus/` (or `$ARGUS_HOME`, mode `0700`) holds:

- `argus.env`: `ARGUS_IMAGE` (default `ghcr.io/2mundos/argus`),
  `ARGUS_VERSION` (a pinned `vX.Y.Z`, never `latest`), `ARGUS_PORT` (8000),
  `ARGUS_CONTAINER` (`argus`), `ARGUS_VOLUME` (`argus-data`), `ARGUS_DOCKER`
  (`0`/`1`), and `ARGUS_EXTRA_ENV`, a file of extra `-e` variables the operator
  edits by hand (for example Litestream). Like any `docker run -e`, these are
  visible in `docker inspect`; the launcher's own secrets (3.2, 5) never go there.
- `age-key.txt`: the age identity. `--age-key FILE` copies an existing
  identity in; otherwise the first `up` creates one with the image's
  `age-keygen`, but only when the volume has no secrets file yet (3.8). Mode
  `0644` inside the `0700` directory, so the container's user (3.12) can read
  the read-only bind mount and other host users cannot reach it. Its public key
  is passed as `SOPS_AGE_RECIPIENTS`.

Flags on `up` change the file; every later command uses only the file. The
defaults match the README's `docker run`, so an existing install can be adopted
without moving data (3.8).

## 3.3 `up` derives the Docker settings

`up` removes the container named in the config (if there is one) and runs it
again from the config. The volume holds all state, so this is how every change
is applied. Without `--docker` the container gets `-p 127.0.0.1:PORT:8000`, the
volume, the age key and the extra env, and no `ARGUS_PUBLIC_URL`, as today.
With `--docker` it also gets:

- the socket `/var/run/docker.sock`, and `--group-add` with the socket's group
  ID as seen from inside a container (`stat` run in the Argus image), which is
  correct on Linux and Docker Desktop alike;
- `--add-host host.docker.internal:host-gateway` and
  `ARGUS_PUBLIC_URL=http://host.docker.internal:PORT`;
- on a Linux engine (`docker info` does not report Docker Desktop), a second
  publish on the `bridge` network's gateway address, as `compose.docker.yaml` does.

`up` waits for `GET /readyz` to return 200, at most `ARGUS_READY_TIMEOUT`
(default 300 s; migrations run at start), and exits non-zero with the last 50
log lines if that runs out or the container exits first. Readiness does not
depend on the admin token: Argus writes `/data/admin-token` only when it
generates one (no `ARGUS_ADMIN_TOKEN` preset and no live admin token yet). `up`
and `token` print the file when it exists and otherwise say that an existing or
preset admin token applies. The file is never waited for.

## 3.4 `update` backs up, upgrades, and rolls back on failure

1. Resolve the target: the argument, or the newest release (the tag in the
   `Location` of `https://github.com/2Mundos/argus/releases/latest`). The same
   version as now is a no-op; an older version is refused (2).
2. `docker pull` the target and print the **Upgrading** section of every notes
   file in its `/app/releases/` newer than the current version and up to the
   target, so skipped releases' migrations are listed too.
3. Ask for confirmation (`-y` skips it).
4. Replace the installed launcher with the target image's `/app/bin/argus`
   (keeping the previous one as `argus.prev`; write to a temporary file in the
   same directory, then rename) and `exec` it, so the steps below run with the
   new version's container settings. The lock (3.7) is held across the `exec`.
5. Record the current image ID and stop the container (`docker stop`, so Argus
   shuts down cleanly). Only then take the backup, offline, with that image in a
   one-off container on the volume (3.5). No write can land after the snapshot,
   so a rollback loses nothing that was acknowledged.
6. Set `ARGUS_VERSION` to the target and run the `up` steps (3.3).
7. If it does not become ready (3.3), roll back: remove the new container,
   restore the backup with the recorded image, start that image, and restore
   `ARGUS_VERSION` and `argus.prev`. Print the failed container's last 50 log
   lines and exit non-zero.

Argus is down from step 5 until the new version is ready; that window is the
cost of a lossless rollback.

With workers, an update repoints the pools it keeps (`nanoclaw.install_dir`,
`nanoclaw.agent_image`, `image`; never `env`) and never prunes a checkout a pool references or a running container still mounts.
Once the new version is ready, pruning leftover checkouts is best-effort: one that
cannot be removed (for example, owned by root) is reported with its path and owner,
and the update still succeeds.

## 3.5 Backups live in the volume

A backup is `/data/backups/argus-<UTC timestamp>-<version>.db` (so names sort
oldest first), written by
SQLite's backup API (`python -c` in an Argus container), so it sits under the
volume's ownership. `argus backup` runs it online in the running container: it
is consistent, but writes after it are not in it, so it is for safekeeping, not
for the rollback in 3.4, which backs up offline. The launcher keeps the newest
5 and deletes older ones. `restore` stops the container, takes an offline
backup of the current database (so the restore itself can be undone), copies
the chosen backup over `/data/argus.db`, removes the `-wal` and `-shm` files,
and starts the image whose version the backup name records (pulling it if
needed), then sets `ARGUS_VERSION` to it. Backups cover the database only; the
artifact files in the volume are not rolled back. With Litestream configured,
the replica keeps working (Litestream starts a new generation after a restore).
For a portable move to another host, data dir or age key, use admin instance
export/import instead ([instance export](instance-export.spec.md)).

## 3.6 What the launcher never touches

It acts on the one container and volume named in its config, and on the worker
containers, network and volumes it names itself ([local workers](local-workers.spec.md) 3.3).
Outside `uninstall` (3.9) it never removes the volume and never prunes images,
so the old image stays available for a rollback or restore. It never stops,
removes or prunes anything it did not name, `uninstall` included.

## 3.7 One mutating command at a time

`up`, `update`, `backup`, `restore`, `down` and `uninstall` take an exclusive lock for their
whole run: config changes, backups, container replacement, restore and
rollback. The lock is `mkdir $ARGUS_HOME/lock` (atomic and portable; `flock`
is not on macOS) with the holder's PID inside. A second command fails at once
and names the holder; a lock whose PID is not running is reported as stale and
removed by `argus unlock`, never silently. `update` keeps the lock across its
`exec` (same PID). `status`, `token` and `logs` take no lock.

## 3.8 First install and adoption

A **first install** is when neither the configured container nor the volume
exists. Then `up` takes `--version` (default: the newest release) and may
create an age key. The newest release is always complete: the workflow makes it
public only after the API image and both worker images exist for both
architectures ([releases](releases.spec.md) 3.9), so `install.sh` and `up` never
select a release whose worker images are missing.

On an **existing install**, the version changes only through `update` or
`restore`; `up --version` is refused and names `argus update`. When there is
no config yet but the container or volume exists, `up` **adopts** it, and
inspects before it removes anything:

- `ARGUS_VERSION` comes from the container's image (`org.opencontainers.image.version`
  label); a `latest` or unlabeled image is refused with the exact version to pass.
- The container must have only what the README's `docker run` gives it: the
  volume at `/data` and a loopback port. Any other environment variable (for
  example `SOPS_AGE_*`, `ARGUS_ADMIN_TOKEN`, `ARGUS_SECRETS_FILE`,
  `LITESTREAM_*`, `ARGUS_PUBLIC_URL`) or mount stops adoption with the list of
  what differs; the operator moves it into the config (`--age-key`,
  `ARGUS_EXTRA_ENV`, `--docker`) and runs `up` again, which then adopts.
- If the volume has a secrets file (`/data/secrets.sops.yaml`) and no
  `--age-key` was given, adoption stops: a new key could not decrypt it.
- A volume without a container has no version to read: `up` then requires
  `--version` with the release that last ran on it.

Nothing is removed until these checks pass. Adoption then stops the old
container and takes an offline backup (3.5) before starting the new one, so the
first launcher-managed start can be undone with `argus restore`.

The **first run** (a first install, or an adoption) also decides whether this
machine runs workers: `up` asks, or takes `--workers` / `--no-workers`
([local workers](local-workers.spec.md) 3.7). Later runs never ask again; the
answer is changed with `argus worker setup` or `argus worker remove`.

## 3.9 `uninstall` removes what the launcher created

`argus uninstall` is the way out of the install line. It acts only on names
the launcher wrote or derives from its config, and first prints every one of
them with what it holds (database size, backup count, whether a secrets file
exists), then asks for confirmation (`-y` skips it; without a terminal and
without `-y` it refuses). It removes, in this order:

1. Stop the desktop tray, if running, and wait for it to release its singleton
   lock before removing anything ([desktop tray](tray.spec.md)). Failure to stop
   it leaves the installation intact and asks the operator to quit it and retry.
2. The native worker host process (if running), the worker containers and
   network as `argus worker remove` does, if workers are set up, and the Argus
   container as `argus down` does.
3. The images the launcher pulled, by exact reference: Argus and the worker
   images at the configured and previous versions (from `argus.prev` and the
   backup names), and the pinned gateway images. An image another container
   still uses is left and reported; nothing is pruned.
4. The worker checkouts under `$ARGUS_DATA_HOME/nanoclaw` and native
   workspaces under `$ARGUS_DATA_HOME/workspaces`.
5. Unless `--keep-data`: the Argus volume (database, artifacts and the backups
   inside it), the gateway volumes, and `$ARGUS_HOME` (config, age key,
   `onecli.env`, `worker.*`). The confirmation names the volume and says that its backups
   and the age key go with it, so `argus backup` cannot save them; copying a
   backup and the key out comes first.
6. The installed launcher and `argus.prev`, last.

With `--keep-data` the volumes and `$ARGUS_HOME` stay, so running the install
line and `argus up` again starts the same install at its configured version
(an existing install, 3.8), with workers if they were set up. A step that
fails is reported and the rest still run; then `$ARGUS_HOME` and the launcher
stay, and the command exits non-zero, so a second `uninstall` finishes the job.

## 3.10 `up` starts the desktop tray

After the server becomes ready, `up` starts the desktop tray in the background
on a desktop or in WSL 2 ([desktop tray](tray.spec.md)). It returns to the terminal
without waiting for the tray to exit. `--no-tray` skips this for one invocation;
headless sessions skip it automatically. Missing tray dependencies or startup
errors leave the server running and do not fail `up`. Repeated starts share one
tray per config directory. `down` leaves the tray open so its Up action can start
Argus again; the tray's own Up and Restart suppress another tray launch.

## 3.11 Terminal output is fancy on a TTY, plain when piped

Long steps (image pulls, the readiness wait, backups, the worker wheelhouse
download and venv install, restore, removals, scaling) show a spinner on a
terminal and close with a step line carrying what finished and its elapsed
time (`✓ Waiting for Argus v0.8.0 to be ready (3s)`); mutating commands end
with a dim note (`Config: ... (done in ...)`, the pre-upgrade backup, the
restored backup's version). All progress goes to stderr. Stdout keeps exactly
the plain result lines, so `argus token`, captured backup names and piped
logs are unchanged, and piped output is byte-identical to a build without
this section. Fancy output is on only when both streams are terminals,
`NO_COLOR` is unset and `TERM` is not `dumb`; `ARGUS_FANCY=1` forces it (a
captured terminal, the tests) and `ARGUS_FANCY=0` disables it, with
`NO_COLOR` always winning. A non-UTF-8 locale gets ASCII spinner frames and
`ok`/`x` marks instead of braille and ✓/✗. `install.sh` carries the same
helpers and contract, duplicated because it is fetched and run on its own
(3.1). A spinner never runs across a confirmation prompt or an `exec`; it is
stopped on every error exit, marked `✗ ... failed` when a step was running.

## 3.12 Who Argus runs as, and who owns the data volume

Argus runs as the image's user, `nobody` (65534:65534). On an install with native workers it
runs with the uid and gid of the launcher's user instead. That user owns the `0700` task
workspaces and the recovery store, so nobody else can preserve, list or expire what is in
them ([task workspace recovery](task-workspace-recovery.spec.md)). The uid adds no power: that
container already holds the Docker socket.

- **One owner.** Every file on the data volume belongs to the user Argus runs as. The owner
  of `/data` is the only record of it, and every one-off container on the volume (backup,
  restore, checks) runs as that owner.
- **The change** happens in `start_container`, with Argus stopped, whenever the owner and the
  wanted user differ: after `worker setup`, `worker remove`, or the first start by this
  launcher. The database is backed up first unless the command already did. File contents and
  modes stay as they are.
- **Interrupted.** `/data/.argus-owner-change` names the new owner until every file has it, and
  `/data` itself changes last. Argus is not started before that; the next command that uses
  the volume finishes the change.
- **Way back.** `argus worker remove` returns the volume to `nobody`, which is needed before
  plain `docker run`, Compose or an older launcher uses it. A failed `update` that puts back
  a launcher without this section does so by itself.
- **Stays `nobody`:** a launcher run by root, rootless Docker, and user namespace remapping,
  where container uids are not host uids. `argus worker status` says so. An engine that does
  not report its security options stops the start; the launcher never guesses.
- **HOME.** The image's `/var/lib/argus` belongs to `nobody`, so another user gets a `tmpfs`
  there for the Docker CLI.

`scripts/launcher_volume_proof.sh` drives the real launcher on a real engine through setup, a
preserve of a private workspace, an interrupted change and the way back. CI's `image` job
runs it.

# 4. Open Questions

1. Engines other than Docker Engine and Docker Desktop (Podman, Colima,
   OrbStack). `host.docker.internal` and the socket path differ; until tested,
   `--docker` on them is unsupported and `up` says which engine it detected.

# 5. Constraints

- POSIX `sh` plus `curl` on the host for terminal commands (`docker` for
  container commands); no `jq`, Python or age on the host. Anything that
  needs more runs inside the Argus image, except the optional `tray`
  companion, whose Python and Qt environment is managed by `uv` on the
  desktop ([desktop tray](tray.spec.md)).
- The launcher never prints secrets except the admin token on `up` and `token`.
  It never passes the age key or token on a command line or in
  `docker inspect`-visible environment: any local user can read a command line, so `curl`
  gets the token's header on standard input.
- Every step that removes or replaces something (container, database file,
  launcher) runs after the checks that could refuse it, under the lock (3.7).
- It changes nothing in the running process or schema; Argus behaves the same
  whether started by the launcher, `docker run` or Compose.

# 6. Implementation Consequences

- New `deploy/argus` (the launcher) and `deploy/install.sh`.
- `deploy/Dockerfile.api` copies `deploy/argus` to `/app/bin/argus`,
  `docs/releases/` to `/app/releases/`, and a checksum-pinned `age-keygen`
  next to `sops`.
- `scripts/test_launcher.py`: runs the launcher against a fake `docker` and
  `curl` on `PATH` that record calls and script responses. It covers config
  creation and adoption, `--docker` flags on a Linux engine and on Docker
  Desktop, an `update` that becomes ready, an `update` that fails and rolls
  back (image, database, version and launcher; the backup is taken after the
  stop), refusing a downgrade and `up --version` on an existing install,
  adoption refused for extra env, mounts or an unkeyed secrets file, `up`
  ready without an admin-token file, a second mutating command refused while
  the lock is held, backup pruning, `uninstall` with and without
  `--keep-data` (only named objects removed, an image still in use left,
  refused without a terminal and `-y`),
  `argus worker setup --native`, `status`, and `remove` (Credential Proxy bind and advertise on Engine, refusal on Docker Desktop,
  no OneCLI/PostgreSQL containers or volumes, `argus-worker` from `PATH`,
  `--purge` cleaning leftover `argus-onecli*`), `--native --keep-nanoclaw`
  (both runtimes' settings, mounts and images at the version with the gateway never
  stopped or recreated, one worker across `up`, update to the next version, a failed
  update rolled back with both, refusals and a failed native start that keep
  NanoClaw, and the way back with `worker setup`), and the first-run worker question
  (asked once; `--workers`, `--no-workers`, no terminal). `install.sh` runs against the same
  fakes: the newest release by default, `ARGUS_VERSION` when set, over HTTPS,
  with the Docker fallback when the fetch fails; `tray --url` with no usable
  cache fetches the companion over HTTPS with no install, skipping stale
  cached companions that predate `--url`. Fancy terminal output (3.11) is
  covered by forcing `ARGUS_FANCY=1` against the same fakes (spinner and step
  lines on stderr, plain stdout) and by asserting piped output and
  `NO_COLOR=1` carry no spinner or step lines.
- README Quickstart becomes the install line and `argus up`. "Run with Docker"
  keeps plain `docker run` and Compose as the manual route.
- [Single-node](single-node.spec.md) 6 names the launcher as the packaged run;
  [releases](releases.spec.md) 1 notes that the image carries the launcher and
  the notes.

## Verification boundary

- Commands: `uv run pytest scripts/test_launcher.py` (also run by
  `make check-changed` when `deploy/argus` or `deploy/install.sh` change);
  `make check`.
- Verified: launcher logic against a fake `docker` (unit level); the image
  contains `/app/bin/argus`, `/app/releases/` and `age-keygen` (CI image build
  and boot).
- Not verified: a real `argus update` across two published releases with a
  migration, on Linux Docker Engine and on Docker Desktop; to be done by hand
  on the first release that ships the launcher and recorded here.
