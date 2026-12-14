---
status: partial
created: 2026-12-14
updated: 2026-12-14
---

# Storage usage: disk use by worker, task and cache family

# 1. Purpose and Scope

Workspaces fill the disk. Before this spec an operator could see free space
(`argus_disk_free_bytes`) and the bytes that
[workspace cleanup](workspace-cleanup.spec.md) freed, but not where the space
went. This spec adds read-only telemetry. It measures the NanoClaw instances
roots and the native worker workspaces roots of local pools, and it breaks the
allocated bytes down by worker, by task and by family (`.venv`,
`node_modules`, Git, other caches and the rest). It shows the result next to
capacity and free space on the existing operator surfaces.

Measurement is kept apart from deletion. The scanner never deletes, moves,
writes or opens a file for reading, and it does not feed any cleanup decision.

# 2. Non-Goals

- No deletion, no new lifecycle or retention policy, and no change to
  workspace cleanup.
- No per-file or per-path report. Contents are never read.
- No periodic background scan. A scan runs when an operator asks for one.
- No measurement of remote targets (a pool whose target does not share this
  node's filesystem).
- No persistence. The last result lives in process memory.

# 3. Decisions Made

## 3.1 What is measured

The roots are `nanoclaw.instances_root` of every `nanoclaw` pool and
`worker.workspaces_root` of every `worker` pool whose target is `docker` and
shares the API's filesystem (the same probe workspace cleanup uses). Pools that
share a root are measured once and reported together (`pools`). Any other pool
is reported with `status: skipped` and reason `remote_target`.

Inside a root:

- each top-level directory whose name matches `[a-z0-9][a-z0-9-]{0,63}` is a
  **worker** (an instance id or a native worker folder);
- a directory named by a UUID directly under a `task-workspaces` directory of a
  worker (`<worker>/task-workspaces/<task>` for native workers,
  `<worker>/groups/<group>/task-workspaces/<task>` for NanoClaw) is a **task**;
- every other top-level entry (tombstones, stray files, odd names) is sized
  into `unrecognized_bytes` and never named.

Each byte belongs to one **family**, decided by the outermost matching
directory on its path: `.venv` and `venv` are `venv`, `node_modules` is
`node_modules`, `.git` is `git`, the other regenerable names of workspace
cleanup (`__pycache__`, `.cache`, `.pytest_cache`, `.next`, …) are `cache`, and
everything else is `other`. A `.git` inside `node_modules` is `node_modules`.

## 3.2 Byte accounting

- Bytes are allocated bytes: `st_blocks * 512`, as in workspace cleanup 3.6. A
  sparse file counts only what it allocates.
- An inode is counted once per scan, keyed by `(st_dev, st_ino)` across every
  root. Roots and entries are walked in name order, and the first worker or task
  seen owns it. The bytes of non-directory
  inodes with more than one link are also summed into `shared_bytes`.
- `reclaim_estimate_bytes` is the `venv` + `node_modules` + `cache` total: what
  removing regenerable directories could free at most. It is an estimate and
  is never added to, or reported as, freed space.
- `cleanup_freed_bytes` is the sum of `workspace_cleanup_runs.bytes_freed`:
  what cleanup actually freed. The two numbers are always separate fields.
- `capacity_bytes` and `available_bytes` come from `statvfs` on each root. The
  scan total sums available bytes over distinct filesystems once.

## 3.3 Safety and bounds

- Symlinks are never followed; a symlink counts only its own inode. A root
  that is a symlink, is not absolute and normalized, or is `/` is refused with
  `root_invalid`.
- The walk does not cross a mount. An entry on another device, or a directory
  listed in `/proc/self/mounts`, is skipped with reason `mount_boundary`.
  An unreadable mount table adds `mounts_unreadable` and the device check
  still applies.
- Directories are opened relative to their parent with `O_NOFOLLOW` and
  checked against the inode first seen (the workspace cleanup walker). A
  directory that changes or disappears is skipped with `changed_during_scan`.
- One budget covers a whole scan: at most `storage_usage_max_entries` entries
  and `storage_usage_max_seconds` seconds of a monotonic clock. When it runs
  out the scan stops and every root not yet finished gets `entry_limit` or
  `time_limit`. A directory deeper than 256 levels is skipped with
  `depth_limit`.
- Errors never fail the scan. A root records `errors` and a reason
  (`permission_denied`, `read_error`, `root_missing`) and goes on.
- The scan runs in a worker thread, one at a time.

## 3.4 Status and staleness

A root is `complete` with no reasons, `partial` with any, `error` when it could
not be opened, and `skipped` when it is remote. The scan is `error` when every
measured root errored, `partial` when any root is not complete, and `complete`
otherwise; before the first scan it is `never`.

`scanned_at` is `Database.now()` at the end of the scan, `age_s` is measured
against the same clock, and `stale` is true when there is no scan or `age_s`
exceeds `storage_usage_stale_after_s`. Stale data is still returned.

## 3.5 Settings

| Env | Default | Meaning |
| --- | --- | --- |
| `ARGUS_STORAGE_USAGE_MAX_ENTRIES` | `1000000` | Entries one scan may visit |
| `ARGUS_STORAGE_USAGE_MAX_SECONDS` | `120` | Wall time one scan may take |
| `ARGUS_STORAGE_USAGE_STALE_AFTER_S` | `21600` | Age after which a result is stale |

## 3.6 Surfaces

- `GET /api/fleet/storage-usage` (manager) returns `StorageUsage`: totals, the
  status of 3.4, the bounds in force, and per root its pools, families,
  reclaim estimate, shared and unrecognized bytes, capacity, available bytes,
  entries scanned, errors and reasons. Workers (top 50) and their tasks
  (top 20) are sorted by bytes, with `workers_total` and `tasks_total`.
- `POST /api/fleet/storage-usage/scan` (manager) starts a scan and waits up to
  `wait_s` (default 5, at most 30) before returning the usage. A second scan
  while one runs is `409 storage_scan_running`.
- `GET /api/metrics` adds `argus_storage_scan_status{status}`,
  `argus_storage_scan_age_seconds`, `argus_storage_bytes{runtime,family}`,
  `argus_storage_reclaim_estimate_bytes{runtime}` and
  `argus_storage_available_bytes` ([operations](operations.spec.md) 3.2). No
  worker, task, pool or path ever becomes a label, so the series count is
  fixed.

Responses carry pool names, instance and task ids, byte counts and fixed
reason codes. They never carry a path, a file name below a worker or task, or
file contents.

# 4. Open Questions

- Should a scan run on a schedule (for example after each cleanup run), or is
  on demand enough?

## Open items

- No dashboard card yet; the Fleet view does not show this data.
- No MCP tool. Adding one changes the tool-token cost and was left out.

# 5. Constraints

- Read-only. No writes to the database or to the measured trees.
- Single node: in-process, no migration, no external service.
- Bounded in entries, time, depth and report size; bounded metric labels.
- No secrets, paths or contents in responses, metrics or logs.
- English only.

# 6. Implementation Consequences

- **Backend:** `apps/api/src/argus_api/fleet/storage_usage.py` (scanner,
  budget, report), routes in `fleet/routes.py`, models in `argus_core.fleet`,
  settings in `config.py`, metrics in `ops.py` and `ops_routes.py`, the scanner
  wired in `main.py`.
- **Tests:** `apps/api/tests/test_storage_usage.py`, on real `tmp_path` trees.

## Verification boundary

- Commands: `uv run pytest -q -p no:cacheprovider apps/api/tests/test_storage_usage.py`.
- Verified: unit and REST level against temporary directories, hardlinks,
  symlinks, a mode-000 directory, an injected mount table and an injected
  clock, with a test database.
- Not verified: a scan of a real node's disks, real bind mounts, or
  production.
