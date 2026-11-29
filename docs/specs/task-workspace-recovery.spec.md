---
status: partial
created: 2026-11-28
updated: 2026-11-28
---

# Task workspace recovery: node-local preservation across NanoClaw instances

# 1. Purpose and Scope

When a task retries on another NanoClaw instance on the same node, its unpublished
work stays in the first instance's directory. [Task workspace](task-workspace.spec.md)
3.7 refuses to start empty without proof, which is correct but blocks operators
when work is still on disk and no shared [checkpoint](task-checkpoint.spec.md)
applies. This spec defines a bounded, node-local path to **preserve** a task
workspace from one instance directory and **restore** it into another instance's
task workspace, with hash-verified manifests, task and claim provenance,
authorization, and fail-closed behaviour. It complements checkpoints; it does
not replace them.

The scope is the Argus API (preserve/list/verify routes and operator CLI), the
shared pool mount and channel restore (`integrations/nanoclaw/argus-workspace-recovery.ts`),
and the extension to [task workspace](task-workspace.spec.md) 3.7 fencing.

# 2. Non-Goals

- No schema change: provenance and archives live on the node's filesystem only.
- No cross-node transfer, no new network service, no automatic publish or push.
- No repair or reset of a live workspace; preserve is read-only on the source.
- No secrets in manifests, responses or logs; sensitive paths follow
  [workspace cleanup](workspace-cleanup.spec.md) 3.5 rules via `workspace_archive`.
- No replacement of checkpoints when a pool already shares `checkpoint_dir`.

# 3. Decisions Made

## 3.1 Store layout and pool mount

- Store: an absolute directory on the Docker host, configured as
  `nanoclaw.workspace_recovery_dir` on a pool (optional). Every instance of the
  pool mounts it read-write at the same path and receives
  `ARGUS_WORKSPACE_RECOVERY_DIR`.
- Layout: `<recovery_dir>/<task id>/<preservation id>/`, where `preservation id`
  is `YYYYMMDDhhmmss-<12 hex>` (same shape as a checkpoint id prefix).
- A directory without a verified manifest is ignored on list and restore.
- Bounds: `ARGUS_WORKSPACE_RECOVERY_MAX_BYTES` (default 256 MiB, same default as
  checkpoints) per preservation; archive uses the shared `workspace_archive` rules.

## 3.2 Integrity manifest and provenance

Each preservation reuses the workspace-cleanup archive format (`format: 1`) plus a
top-level `provenance` object:

| Field | Meaning |
| --- | --- |
| `task_id` | Canonical task uuid |
| `attempt` | Attempt number preserved |
| `claim_id` | `task_attempts.id` row when known |
| `agent_id` | Holder of the source workspace |
| `owner_node_id` | Last reported node id, or null |
| `source_instance_id` | NanoClaw instance directory name |
| `repository_url` | Normalized URL, no credentials |
| `branch` | Task branch at preservation time |
| `preserved_at` | ISO timestamp |
| `preserved_by` | Actor (`admin:…`, `cli`, operator id) |

After write, `workspace_archive.verify` runs; any hash mismatch is discarded and
the API returns fail-closed.

## 3.3 Authorization

| Action | Who |
| --- | --- |
| Preserve from a source instance path | Admin only (REST/MCP/CLI on the host) |
| List preservations for a task | Manager or worker with task read grant |
| Restore into the local instance | The channel on claim, when the directory is set |
| Verify one preservation | Manager or admin (metadata + re-hash) |

Preserve refuses when the source path does not resolve under the pool's
`instances_root`, the task id directory name is not a canonical uuid, or the
group folder is not `argus-<pool>-<instance id prefix>`.

## 3.4 Preserve

1. Resolve `<instances_root>/<source instance>/groups/<group>/task-workspaces/<task id>`.
2. Scan read-only; archive only that repository (never sibling tasks).
3. Write under `<recovery_dir>/<task id>/<preservation id>/`, verify, `0700`.
4. Record `task.workspace_preserved` with task id, attempt, preservation id,
   and whether `has_wip` was true (no path, no bytes).

If there is no WIP, the archive still records the empty repository state so a
restoration can prove absence to the fence (manifest `has_wip: false`).

## 3.5 Restore (channel)

On attempt > 1, after [checkpoint](task-checkpoint.spec.md) restore and before
`fencePriorWorkspaces`:

1. When `ARGUS_WORKSPACE_RECOVERY_DIR` is set, list verified preservations for
   the task, newest first.
2. Pick the newest whose provenance `repository_url` and `branch` match this
   claim (same rules as checkpoint identity).
3. Restore only when the local task workspace is absent or pristine (no commits,
   no index or worktree changes), matching checkpoint conflict rules.
4. Re-verify every artifact hash before applying; refusal is
   `env_workspace_prior_unavailable` with a redacted reason, not a silent skip.
5. Success sets `hasLocalWork` for the fence.

Restore uses the same git bundle and patch steps as
`workspace_restore` (Python) and the channel port in
`argus-workspace-recovery.ts`.

## 3.6 Fencing proof integration

The fence ([task workspace](task-workspace.spec.md) 3.7) unchanged in logic: after
a verified local restore, `hasLocalWork` is true and unproven prior rows that
held only filesystem work on another instance no longer block when the
preservation manifest shows the same task and branch. A prior `saved` checkpoint
on another node still yields `env_workspace_prior_unavailable` when this node's
store cannot restore it. A preservation with `has_wip: false` supports operator
attestation flows; it does not replace [finalization](task-finalization.spec.md)
3.3.1 admin attestation for live owners.

## 3.7 Operator recovery entrypoint

`python -m argus_api.fleet.task_workspace_recovery`:

- `preserve <group dir> <task id> <recovery dir> <provenance.json>`
- `restore <archive dir> <workspace path>`
- `verify <archive dir>`
- `list <recovery dir> <task id>`

The REST API mirrors preserve and list for admins; verify is available to managers.

# 4. Open Questions

- Should a successful preserve also write a checkpoint into a shared `checkpoint_dir`
  when both mounts are configured?
- Retention: how many preservations per task and for how long?
- Should restore report a `wip` observation with a stable preservation reference?

## Open items

- **Dashboard and MCP tools** for preserve/list beyond the admin REST routes and
  `get_task_recovery` metadata.
- **Automatic preserve** when an instance is terminated with unpublished task
  workspace work (ties to workspace cleanup, not started).

# 5. Constraints

- Single node ([single-node](single-node.spec.md)): local filesystem only.
- Never modify the source workspace during preserve.
- English only in manifests, errors and audit events.

# 6. Implementation Consequences

- `apps/api/src/argus_api/fleet/task_workspace_recovery.py`: preserve, restore,
  list, verify, CLI; `test_task_workspace_recovery.py`.
- `apps/api/src/argus_api/tasks/workspace_recovery.py`: path resolution, API
  models, audit events.
- `apps/api/src/argus_api/tasks/routes.py`: admin preserve and list routes.
- `packages/core/src/argus_core/fleet.py`: optional `workspace_recovery_dir`;
  `apps/api/src/argus_api/fleet/runtimes.py`: mount and env.
- `integrations/nanoclaw/argus-workspace-recovery.ts` + test; `argus.ts`
  `workspacePreflight` calls restore before the fence.
- [Task workspace](task-workspace.spec.md): cross-instance open item narrows to
  cross-node transfer (still out of scope).

## Verification boundary

- Commands: `uv run pytest -q -p no:cacheprovider apps/api/tests/test_task_workspace_recovery.py`;
  `integrations/nanoclaw/provision.sh check` for `argus-workspace-recovery.test.ts`.
- Verified: disposable git fixtures, shared recovery directory on a temporary
  filesystem; API preserve/list with in-memory database.
- Not verified: production pool mounts, multi-node, or a full worker image claim loop.