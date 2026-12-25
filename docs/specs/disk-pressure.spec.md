---
status: partial
created: 2026-12-14
updated: 2026-12-25
---

# Disk pressure: bounded safe reclamation on native workers

# 1. Purpose and Scope

A native worker keeps finished task workspaces until their TTL ([task
workspace](task-workspace.spec.md) 3.8), the dependency and tool caches inside
terminal tasks' workspaces until the hourly sweep reclaims them (3.8.1), and a
[dependency download cache](dependency-cache.spec.md) up to its quota. These paths run on their own
schedule, whatever the free space. When the filesystem that holds the task
workspaces runs low, nothing reacts until the next hourly sweep, and that sweep
does not care how full the disk is.

This spec adds an opt-in pressure controller on the native worker. It measures
the free space of the workspaces volume and, under pressure, drives the existing
safe cleanup paths sooner and in a fixed order. It does not add a cleanup path,
a deletion rule or a scheduler.

# 2. Non-Goals

- No new deletion rule. The controller only calls paths that already exist and
  already prove what they remove. It never shortens `task_workspace.retain_days`
  or asks Argus for a different verdict.
- No Docker, image, volume, host or general filesystem cleanup. Only the dep
  cache store and the worker's own `task-workspaces` directory are in scope.
- No change of defaults or live thresholds. It is off unless
  `ARGUS_DISK_PRESSURE` is set; the TTL sweep and the cache quota behave as
  before.
- NanoClaw instances are not covered: their workspaces live on the host, and
  [workspace cleanup](workspace-cleanup.spec.md) 3.7 already has its own
  low-disk mode for terminated instances.

# 3. Decisions Made

## 3.1 Telemetry

The worker measures `statvfs` of its group directory,
`<workspaces_root>/<instance id>`: bytes available to the process and total
bytes. A sample carries the time it was taken. A sample that fails, reports a
zero total, or is older than `ARGUS_DISK_PRESSURE_MAX_SAMPLE_AGE_S` is stale,
and a stale sample never triggers a removal: the pass is recorded as
`stale_metrics`, and a removal step in progress stops at its next check.
[Storage usage](storage-usage.spec.md) stays a read-only API view; the worker
does not depend on it, because the API may not share the worker's filesystem.

## 3.2 Watermarks, hysteresis and cooldown

- Free space below `low_free_pct` starts a pressure episode.
- The episode ends only when free space reaches `high_free_pct`, which must be
  higher. Between the two, an open episode keeps reclaiming and a closed one
  does nothing.
- One reclaiming pass runs at most once per `cooldown_s`. A skipped pass
  (`busy`, `lock_error`, `stale_metrics`) also waits for the cooldown.
- A pass runs from the worker's existing idle hook
  (`NativeAttemptHooks.on_idle`, called by the claim loop between claims),
  before the hourly TTL sweep. There is no new loop or timer.
- A non-blocking `flock` on `<group>/.argus-disk-pressure.lock` keeps two
  processes on the same instance directory from running a pass at once; a held
  lock records `busy`. Any other failure to create or take the lock (a full
  volume, permissions) records `lock_error` with the errno in `skips`, logged as
  a warning; the pass does not run.

## 3.3 Order and bounds of a pass

Each pass targets the bytes needed to reach the high watermark and stops as
soon as a fresh sample shows them. It runs, in order:

1. **Verified disposable caches.** `DepCache.reclaim` removes least recently
   served blobs across all scopes. A blob counts only when it is a regular
   file at `scopes/<key>/blobs/<algo>/<digest>` whose name is a digest of that
   algorithm; any other entry (a symlink, FIFO or stray directory too) is left
   and counted as `unknown_kept`. Each
   removal takes the scope's `.lock`, the lock admission and quota eviction
   already take. Blobs are content addressed and the next miss downloads them
   again through the task's own path. The step is skipped when the cache is off
   (`dep_cache_off`) or the store is on another filesystem
   (`dep_cache_other_volume`), since removing it would not help this volume.
2. **Verified caches inside workspaces.** `WorkspaceRetention.sweep` with
   `phase="caches"` runs the cache reclaim of task workspace 3.8.1 unchanged:
   only tasks Argus marks `caches_reclaimable`, the same clean proof, ignored
   and regenerable caches only, the second verdict and the trash rename. It
   follows `ARGUS_WORKER_CACHE_RECLAIM`: when that is `off` it removes nothing,
   and its per-pass task cap still applies.
3. **Already expired workspaces.** The same sweep with `phase="expire"` runs
   the TTL path of task workspace 3.8 unchanged: only `expired` verdicts from
   Argus, the clean and published proof, the second verdict and the tombstone
   rename. When the TTL is off (`retain_days` 0), it removes nothing.

Steps 2 and 3 are skipped once a fresh sample shows the target reached; each
asks a `stop` check before every workspace it would act on. Per-pass limits
bound all steps together: `max_items` (blobs removed plus workspaces acted on)
and `max_bytes` (blob bytes removed, and measured free-space gain for
workspaces). A workspace is acted on when a removal in it succeeds or fails (in
a dry run, would be made); one that is only examined and kept does not count.

## 3.4 What is never touched

Workspaces with unpublished work, open or checkpointing tasks, tasks with an
active lease, tasks Argus does not know, symlinks, mounts and workspaces that
enclose the checkpoint or recovery store all stay, as in task workspace 3.8.
Checkpoints, preservations and archives live outside both paths. Files the
controller cannot prove to be cache blobs or task workspaces stay.

## 3.5 Dry run

`dry_run` runs the same pass and removes nothing: the store step reports the
blobs and bytes it would remove; the workspace cache step proves and measures
each task's caches as the cache reclaim's own `dry_run` mode does (counted
`dry_run_cache_dry_run`); the TTL step proves each expired workspace clean and
counts it as `dry_run_clean` (or `dry_run_unpublished`, ...). None of them asks
the second verdict, renames, purges a tombstone or the cache trash, or reports
to Argus. The
episode stays open in a dry run.

## 3.6 Audit and alert

Every pass that acts or is skipped logs one `disk pressure:` line with a JSON
object: `mode`, `outcome` (`reclaimed`, `recovered`, `exhausted`, `dry_run`,
`busy`, `lock_error`, `stale_metrics`), free bytes before and after, the measured
`free_delta`, `total`, each step's counts (items, bytes, `unknown_kept`,
`limited`, the sweep outcomes) or error class, and the `skips` reasons. TTL
removals and cache reclaims are also reported to Argus as the hourly sweep
reports them.

When free space is still below the low watermark after a pass, and neither a
limit (`max_items`, `max_bytes`, the cache reclaim's per-pass task cap, counted
`cache_deferred`) nor the hourly sweep's held lock (`<step>_busy` in `skips`)
left something untried, no safe recovery remains: the outcome is `exhausted`,
`alert` is true and the line is logged at error level. The episode stays open,
and later passes try again after the cooldown.

## 3.7 Interrupted cleanup

A step that raises is recorded with its error class and the next step still
runs. A blob removal is a single `unlink`; a workspace removal is the TTL
tombstone rename and a cache removal the trash rename, which the next sweep
finishes. The next pass starts from a
fresh sample.

## 3.8 Settings

Worker environment, read at start; an invalid value fails `argus-worker`
start. `MAX_ITEMS` and `MAX_BYTES` are whole numbers:

| Variable | Default | Meaning |
|---|---|---|
| `ARGUS_DISK_PRESSURE` | `off` | `off`, `dry_run` or `on` |
| `ARGUS_DISK_PRESSURE_LOW_FREE_PCT` | `10` | free percent that starts an episode |
| `ARGUS_DISK_PRESSURE_HIGH_FREE_PCT` | `15` | free percent that ends it; above low, at most 100 |
| `ARGUS_DISK_PRESSURE_COOLDOWN_S` | `900` | seconds between passes |
| `ARGUS_DISK_PRESSURE_MAX_ITEMS` | `200` | blobs plus workspaces acted on per pass |
| `ARGUS_DISK_PRESSURE_MAX_BYTES` | `53687091200` | bytes freed per pass |
| `ARGUS_DISK_PRESSURE_MAX_SAMPLE_AGE_S` | `60` | older samples are stale |

# 4. Open Questions

- Should an `exhausted` alert also reach Argus as a fleet health signal rather
  than only the worker log?

## Open items

- No API, metrics or dashboard surface; the audit is the worker log line.
- Launcher settings (`argus worker setup --native`) do not set the variables.

# 5. Constraints

- Single node, local filesystem, no external service, off by default.
- No new deletion rule: every removal goes through a path another spec owns.
- English only.

# 6. Implementation Consequences

- **Worker:** `apps/worker/src/argus_worker/workspace/pressure.py` (settings,
  sample, controller, audit), `DepCache.reclaim` in `workspace/depcache.py`,
  `dry_run`, `stop` and `phase` on `WorkspaceRetention.sweep` in
  `workspace/retention.py`, `dry_run` on `CacheReclaim.reclaim` in
  `workspace/cachereclaim.py`, wired in `hooks.py` (`on_idle`) and `cli.py`.
- **Tests:** `apps/worker/tests/test_disk_pressure.py`.

## Verification boundary

- Commands: `uv run pytest -q -p no:cacheprovider apps/worker/tests/test_disk_pressure.py apps/worker/tests/test_workspace_retention.py apps/worker/tests/test_depcache.py apps/worker/tests/test_workspace_cachereclaim.py`.
- Verified: a simulated free-space probe that follows real blob removals, a
  real dependency store layout, real git workspaces with installed caches
  under the real sweep, with a fake Argus for verdicts.
- Not verified: a real full filesystem, a real native worker process or a
  fleet node.
