---
status: partial
created: 2026-11-28
updated: 2026-12-24
---

# Task workspace recovery: node-local preservation across worker instances

## Open items

- **Preserve on a launcher install does not work yet.** The API container runs as `nobody`.
  It cannot read a `0700` task workspace of the launcher's user, nor write into that user's
  recovery store. Worker-side checkpoints and restores are not affected.

  **Decided (2026-12-24): run the API container with the launcher user's uid and gid**, on
  installs with native workers. The alternative, a host-side helper that preserves for the API,
  is rejected: archives are `0700`, so the API could still not list them or apply retention
  (3.10), and it needs a second path for the audit event. The uid gives the API no
  new power there, because that container already holds the Docker socket.

  To build, with a proof on a real Docker host before release:
  - `--user` on the API container and on the launcher's one-off containers that use the data
    volume (backup, restore, key checks), so no file changes owner again;
  - one ownership change of the existing data volume, with Argus stopped, after a backup, and
    safe to repeat when interrupted;
  - a way back: an older launcher or image starts that volume as `nobody`;
  - a refusal, not a guess, where the uid means something else (rootless Docker, user
    namespace remapping) and when the launcher runs as root.

# 1. Purpose and Scope

When a task retries on another worker instance on the same node, its unpublished
work stays in the first instance's directory. [Task workspace](task-workspace.spec.md)
3.7 refuses to start empty without proof, which is correct but blocks operators
when work is still on disk and no shared [checkpoint](task-checkpoint.spec.md)
applies. This spec defines a bounded, node-local path to **preserve** a task
workspace from one instance directory and **restore** it into another instance's
task workspace, with hash-verified manifests, task and claim provenance,
authorization, and fail-closed behaviour. It complements checkpoints; it does
not replace them.

The scope is the Argus API (preserve/list/verify routes and operator CLI), the
native worker recovery implementation (`apps/worker/src/argus_worker/workspace/recovery.py`,
`.checkpoint`, `.checkout`; [native worker](native-worker.spec.md)), and the
extension to [task workspace](task-workspace.spec.md) 3.7 fencing.

The active store of a worker is the `worker` pool's
`worker.workspace_recovery_dir` (which the host launcher sets to
`<Argus home>/workspace-recovery`). Native agents register without an instance,
so the API resolves their attempts to the `worker` pools' single recovery store
(distinct stores across `worker` pools are refused) and finds the source
workspace under `<worker.workspaces_root>/<instance>/task-workspaces/<task>`;
`source_instance_id` is then that directory name (`native` from the launcher).
Retention sweeps the `worker` pools' stores. The retired NanoClaw TypeScript
channel (`integrations/nanoclaw/argus-workspace-recovery.ts`) has been removed;
the archive format (`format: 1`) is unchanged, so existing preservations
created before NanoClaw retirement remain readable and restorable.

# 2. Non-Goals

- No schema change: provenance and archives live on the node's filesystem only.
- No cross-node transfer, no new network service, no automatic publish or push.
- No repair or reset of a live workspace; preserve is read-only on the source.
- No secrets in manifests, responses or logs; sensitive paths follow
  [workspace cleanup](workspace-cleanup.spec.md) 3.5 rules via `workspace_archive`.
- No replacement of checkpoints when a pool already shares `checkpoint_dir`.

# 3. Decisions Made

## 3.1 Store layout and pool configuration

- Store: an absolute directory on the Docker host, configured as
  `worker.workspace_recovery_dir` on a `worker` pool (optional). The host
  launcher passes it to `argus-worker` as `ARGUS_WORKSPACE_RECOVERY_DIR` and
  bind-mounts it into the API container at the same path.
- Layout: `<recovery_dir>/<task id>/<preservation id>/`, where `preservation id`
  is `YYYYMMDDhhmmss-<12 hex>` (same shape as a checkpoint id prefix).
- A directory without a verified manifest is ignored on list and restore.
- Bounds: `ARGUS_WORKSPACE_RECOVERY_MAX_BYTES` (default 256 MiB, same default as
  checkpoints) per preservation; archive uses the shared `workspace_archive` rules.

## 3.2 Integrity manifest and provenance

Each preservation reuses the workspace-cleanup archive format (`format: 1`) plus:

| Field | Meaning |
| --- | --- |
| `kind` | Always `"task_workspace_preservation"` |
| `has_wip` | Top-level bool: whether the scanned repository had unpublished work |
| `repository_url` | Normalized URL, no credentials |
| `branch` | Task branch at preservation time |
| `provenance` | Object below (None fields omitted) |

Provenance fields:

| Field | Meaning |
| --- | --- |
| `task_id` | Canonical task uuid |
| `attempt` | Attempt number preserved |
| `claim_id` | `task_attempts.id` row when known |
| `agent_id` | Holder of the source workspace |
| `owner_node_id` | Last reported node id, or null |
| `source_instance_id` | Instance directory name (`native`, or historical instance id) |
| `repository_url` | Normalized URL, no credentials |
| `branch` | Task branch at preservation time |
| `preserved_at` | ISO timestamp |
| `preserved_by` | Actor (`admin:…`, `cli`, operator id) |

Manifest bytes are written with `json.dumps(..., indent=2, sort_keys=True)`.
`manifest.sha256` is the sha256 of those exact bytes (mode `0600`). After write,
`workspace_archive.verify` re-hashes every artifact and the digest is checked;
any mismatch is discarded and the API returns fail-closed.

## 3.3 Authorization

| Action | Who |
| --- | --- |
| Preserve from a source instance path | Admin only (REST/CLI on the host) |
| List preservations for a task | Manager or worker with task read grant |
| Restore into the local instance | `argus-worker` on claim, when `ARGUS_WORKSPACE_RECOVERY_DIR` is set |
| Verify one preservation | Manager or admin (metadata + re-hash) |

Preserve refuses when the source path does not resolve under the pool's
`worker.workspaces_root` or the task id directory name is not a canonical uuid.

## 3.4 Preserve (API host, Python)

1. Resolve `<worker.workspaces_root>/<source instance>/task-workspaces/<task id>`.
2. Scan **only** that directory (`workspace_archive.scan` with `base` = the task
   workspace and its single repo at `rel == "."`); never the whole instance and
   never a sibling task. Refuse `workspace_missing` when it is not a git repository.
3. Archive under `<recovery_dir>/<task id>/<preservation id>/`, rewrite the
   manifest with `kind`, `provenance`, `repository_url`, `branch`, `has_wip`,
   write `manifest.sha256`, verify, `0700`. The source tree is never modified.
4. Record `task.workspace_preserved` (attempt, preservation id, source instance,
   `has_wip`) in a short write **after** the archive finishes outside the
   transaction (`tx.now` for the event timestamp).

If there is no WIP, the archive still records the empty repository state
(`has_wip: false`).

## 3.5 Restore (`argus-worker`, Python)

On attempt > 1, after [checkpoint](task-checkpoint.spec.md) restore and before
the prior-workspace fence, when `ARGUS_WORKSPACE_RECOVERY_DIR` is set, the local
task workspace was absent before this claim, and checkpoint restore did not
create one:

1. List verified preservations for the task, newest first (omit corrupt or
   digest-mismatched directories).
2. The newest verified entry must match this claim or the restore refuses
   (`env_workspace_prior_unavailable`, redacted reason):
   - `provenance.task_id` equals the claim task id (canonical uuid)
   - `repository_url` matches the normalized repository URL
   - `branch`, when present, equals `argus/task-<id8>`
   - `provenance.attempt <` this claim's attempt (never same or newer)
   - destination must not already exist; workspace root must resolve under
     `<instance_dir>/task-workspaces`
3. If none is verified, return not-restored without silently applying anything.
4. Rebuild into a `.tmp-restore-<taskId>-<hex>` sibling with hardened `git`
   (`GIT_*` stripped, `GIT_CONFIG_NOSYSTEM=1`, `GIT_CEILING_DIRECTORIES`,
   `core.hooksPath=/dev/null`) and `tar` for the untracked archive:
   `git init -q --template=`, symbolic-ref HEAD, fetch the named bundle,
   reset when the manifest has a head (then require a clean index/worktree
   against that commit), apply staged/unstaged patches by the exact artifact
   names in `repos[0].artifacts`, extract `untracked.tar` only after validating
   every `tar -tf` member (refuse absolute, `..`, empty parts; refuse non-regular
   / non-symlink members). Missing `tar` fails closed.
5. Re-check HEAD against the manifest head when present; discard the temp dir
   on any mismatch.
6. `rename(tmp, dest)`; remove the temp dir on every failure path.
7. Return the verified `PreservationProof` (3.6). A refused restore blocks the
   claim.

## 3.6 Fencing proof integration

After a verified preservation restore, `hasLocalWork` is true and
`refusedNoWork` stays **false** (this attempt holds real restored work, so its
own checkpoint must still be saved at the end). The fence accepts an optional
`preservationProof` applied to the same `elsewhere` set as the checkpoint
`restoreProof`, independently of it:

`priorReconciledByPreservationProof(prior, proof, ctx)` is true only when:

- `prior.checkpoint_state !== "saved"` — a preservation **never** clears a
  `saved` row (those bytes may be newer than the preservation; the claim keeps
  `env_workspace_prior_unavailable`)
- `prior.attempt === proof.attempt` (exact equality)
- `proof.taskId === ctx.taskId` and
  `sameRepositoryRemote(proof.repositoryUrl, ctx.repositoryUrl)`
- `proof.preservationId` matches `^[0-9]{14}-[0-9a-f]{12}$`,
  `proof.manifestSha256` matches `^[0-9a-f]{64}$`,
  `proof.branch === taskBranch(proof.taskId)`

Ambiguity between two foreign rows of the same attempt reconciles neither (same
one-row-per-attempt rule as checkpoint restore). `hasLocalWork` alone still
reconciles nothing. A `saved` row still blocks unless a checkpoint restore proof
reconciles it.

## 3.7 Operator recovery entrypoint

`python -m argus_api.fleet.task_workspace_recovery`:

- `preserve <group dir> <task id> <recovery dir> <provenance.json>`
- `restore <archive dir> <workspace path>` (API-host operator helper)
- `verify <archive dir>`
- `list <recovery dir> <task id>`

The REST API mirrors preserve (admin) and list (manager). Verify is available to
managers via the shared verify path on the store.

## 3.8 Automatic preserve on termination

After the reconciler commits an instance as terminated (drain, recycle or crash
reconciliation), `fleet/termination_preserve.py` runs before workspace cleanup is
notified. For each task whose attempts ran on the instance, when the pool has
`workspace_recovery_dir` and the task workspace scans with unpublished work, it calls
the operator preserve path (3.4) with actor `system:instance-terminated`; no second
archive code exists. The `task.workspace_preserved` event then also carries
`trigger: "instance_terminated"`, `manifest_sha256` and each artifact's path, bytes
and SHA-256. A task already preserved from that instance, one without unpublished
work, and a missing workspace are skipped, so a repeated termination records no
second entry or event. The source is only read; operator routes and refusals are
unchanged.

## 3.9 Preserve writes no checkpoint

Preserve (3.4, 3.8) writes only its own archive under `workspace_recovery_dir`. It
never writes into a shared `checkpoint_dir`, even when both mounts are configured:
the two stores keep separate proofs and fencing rules ([checkpoint](task-checkpoint.spec.md)).
A regression test pins this.

## 3.10 Retention

- Count: after a preserve, only the newest `workspace_recovery.max_preservations`
  (default 3) verified preservations of that task are kept; older ones are deleted.
  The operator CLI preserve prunes with the default, since it has no database.
- Age: `workspace_recovery.retain_days` (default 7) after a task reaches a terminal
  state (`updated_at`), all of its preservations are deleted. A supervised hourly
  loop (`fleet/preservation_retention.py`) applies both rules to every task
  directory in the store of each pool that sets `workspace_recovery_dir`.
- Both keys are global-only admin settings ([settings](settings.spec.md) 3.15).
- Only `<recovery_dir>/<task uuid>/` directories are touched. The sweep skips
  checkpoint directories, relative or symlinked paths, non-uuid names, and tasks
  that are not in the database. Each removal records
  `task.workspace_preservations_removed` (`preservation_ids`, `reason`).

## 3.11 Restore reports a wip observation

After `argus-worker` restores a preservation, preflight POSTs
`/tasks/<id>/observations` for this attempt with a `wip` claim:
`ref = preservation:<preservation id>:<manifest sha256>` and a summary saying the
workspace was restored from that preservation. The call is best effort: a failure is
logged and the restore stands. Nothing is posted when nothing was restored.
`deriveWorkspaceWip` leaves a `preservation:` ref alone, like `checkpoint:` and input
refs. The continuation schema is unchanged, and there is no CLI, dashboard or MCP
equivalent: only the worker restore reports it.

# 4. Open Questions

None.

# 5. Constraints

- Single node ([single-node](single-node.spec.md)): local filesystem only.
- Never modify the source workspace during preserve.
- English only in manifests, errors and audit events.

# 6. Implementation Consequences

- `apps/api/src/argus_api/fleet/task_workspace_recovery.py`: preserve, list,
  verify, operator CLI restore; `test_task_workspace_recovery.py`.
- `apps/api/src/argus_api/tasks/workspace_recovery.py`: path resolution, API
  models, audit events (archive outside `db.write()`); prunes after a preserve.
- `apps/api/src/argus_api/fleet/preservation_retention.py` +
  `test_preservation_retention.py`: count and age retention, hourly loop wired in
  `main.py`; keys in `settings/registry.py`; dashboard Settings card.
- `apps/api/src/argus_api/fleet/termination_preserve.py` + `test_termination_preserve.py`:
  automatic preserve on termination, wired in `main.py`.
- `apps/api/src/argus_api/tasks/routes.py`: admin preserve and manager list routes.
- `apps/api/src/argus_api/mcp_server.py`: `list_workspace_preservations` (manager)
  and `preserve_task_workspace` (admin) wrap those routes, metadata only
  ([MCP operations](mcp-operations.spec.md)); tests in `test_mcp_orchestrator_reads.py`.
- `apps/dashboard/src/views/TaskWorkspacePreservations.tsx`, shown on the task
  detail page: the list (hidden on 403, muted when unconfigured, reloaded on
  events about the task) and an admin preserve action (hidden after a 403).
- `packages/core/src/argus_core/fleet.py`: optional `WorkerOptions.workspace_recovery_dir`.
- `apps/worker/src/argus_worker/workspace/`: `recovery.py` (preservation
  restore and `PreservationProof`), `checkpoint.py`, `checkout.py` (calls
  restore after checkpoint restore and before the fence, then posts the `wip`
  observation in 3.11).
- [Task workspace](task-workspace.spec.md): cross-instance open item narrows to
  cross-node transfer (still out of scope).

## Verification boundary

- Commands: `uv run pytest -q -p no:cacheprovider apps/api/tests/test_task_workspace_recovery.py apps/api/tests/test_preservation_retention.py apps/worker/tests/test_workspace_recovery.py`.
- Verified: disposable git fixtures, shared recovery directory on a temporary
  filesystem; API preserve/list with in-memory database; native worker restore,
  fencing proof, and `wip` observation reporting.
- Not verified (operator and out-of-CI limits, not open implementation items):
  production pool mounts, multi-node, or a full worker image claim loop.
