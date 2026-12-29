---
status: implemented
created: 2026-10-27
updated: 2026-12-29
---

# Task workspace: a stable per-task git workspace, checked before the model

# 1. Purpose and Scope

A task on a project with a configured repository used to get a checkout only when
it listed `repository:write`. Workers on other tasks saw an empty workspace. This
spec covers the workspace half of P2 in
[worker efficiency](../drafts/2026-10-24.worker-efficiency.draft.md). The NanoClaw
channel gives each such task one git workspace at a fixed path, keyed by task id,
and checks it in code before any model starts ([project code
availability](project-code-availability.spec.md) decides when the channel
prepares it). A broken workspace blocks the task with a typed environment reason,
as the channel preflight in [failure classes](failure-classes.spec.md) 3.3 already
does for the repository.

The scope is the NanoClaw channel (`integrations/nanoclaw/argus-workspace.ts` and
its call in `runTask`) and the new block reasons in Argus. The native worker uses
the same path, branch, validation and fences, but also fills an empty workspace
from the forge and starts the engine in it
([native worker](native-worker.spec.md) 3.1).

# 2. Non-Goals

- No fetch, clone or push on the NanoClaw host, and no credential on the host
  side. The host only runs `git init` and `git remote add`. The worker fetches and pushes
  inside the session container, through the OneCLI gateway.
- No repair. An existing workspace is never reset, cleaned, re-pointed, and is
  deleted only by the TTL in 3.8 or by instance cleanup. Whatever it holds is the task's work in progress.
  The one exception is a native worker reclaiming proven, ignored dependency and tool
  caches of a terminal task (3.8.1); tracked files and local work are never touched.
- No canonical host checkout is mounted, and PR operations do not move to the
  orchestrator.
- No resume of an interrupted attempt (P4); see
  [task checkpoint](task-checkpoint.spec.md).
- No executor credential probe. `env_executor_auth` stays reserved (failure
  classes 3.3).
- No byte quota (3.9). Retention of a finished task's live workspace is the TTL in
  3.8; [workspace cleanup](workspace-cleanup.spec.md) still removes the workspaces of a
  terminated instance. Nothing else deletes a workspace.
- No schema change; the API change is the claim's `prior_workspaces` and the new
  block reasons (3.7).

# 3. Decisions Made

## 3.1 Location, key, branch and isolation

- Host path: `<agent group dir>/task-workspaces/<task id>`. The agent group
  dir is `groups/<folder>` under the NanoClaw working directory, which is the
  instance directory `<instances_root>/<instance id>`. The session container
  mounts the group dir at `/workspace/agent`, so the worker sees
  `/workspace/agent/task-workspaces/<task id>`.
- The key is the task id, not the attempt. Every attempt of a task on the same
  instance gets the same path. The id must be a canonical lowercase UUID (Argus
  task ids are uuid4); anything else is refused, so no id can name a path
  outside the root.
- Branch: `argus/task-<first 8 hex of the task id>`.
- Origin is the task's normalized repository URL (`task.repository_url`, set by
  the repository preflight). A URL with userinfo is refused before anything is
  written, so a credential never reaches `.git/config`. The preflight may change a
  GitHub task's URL to GitHub's verified letter-case spelling
  ([GitHub repositories](github-repositories.spec.md) 3.3); an existing origin is
  never rewritten to follow it.
- The workspaces root and every workspace are created with mode `0700`. The
  session container runs as the host's uid, so the worker can use them.
- Host git is hardened against a `.git` the worker controls: inherited `GIT_*`
  variables are dropped, `GIT_CEILING_DIRECTORIES` is the workspaces root,
  system config is off, hooks go to `/dev/null`, fsmonitor is off, `git init`
  uses an empty template, and origin is read with `git config --file` (no
  includes). Each workspace sets `core.hooksPath` to
  `/usr/local/lib/argus/git-hooks` (the image directory that contains
  `commit-msg`) so the agent image's commit-msg hook runs for worker commits; the host still passes `-c core.hooksPath=/dev/null` on its
  own git invocations so preparation never executes worker hooks.

## 3.2 Lifecycle

1. The channel claims the task, takes the leases and runs the repository
   preflight (failure classes 3.3).
2. When the task's project has a configured repository, the channel prepares the
   workspace after preflight. Tasks on `global` or projects without a repository
   skip this step.
3. First attempt: the channel builds the workspace in a hidden temporary
   directory (`.tmp-<task id>-*`) under the root. It runs `git init` with HEAD
   on the task branch (unborn, no commits) and adds `origin`, then renames the
   directory into place. A workspace is therefore either absent or complete.
   When a concurrent prepare of the same task wins the rename, the loser
   removes only its own temporary directory and validates the winner's.
4. Later attempts: the workspace exists. Validation (3.4) runs read-only first;
   on failure nothing changes. When validation passes, the channel may set
   `core.hooksPath` to `/usr/local/lib/argus/git-hooks` if it is missing or
   wrong (worker-facing config only; host git still disables hooks). A
   concurrent first prepare that loses the rename runs the same adoption step
   after validation so mixed-version races still pick up the hook path. The
   workspace is reported with `created: false`.
5. Then the continuation preflight and injection run as before. The prompt
   carries: `Workspace: <container path>, branch <branch>, remote origin <url>;
   run git fetch and work in this directory; do not create another checkout.`
   It adds that the directory may hold work from an earlier attempt, to keep.
6. On a failure the channel calls `POST /tasks/{id}/block` with the reason and
   the redacted error, finishes the task and releases the repository lease, as
   for the other preflight checks. No model session starts and no attempt is
   spent.

## 3.3 Limits

- `ARGUS_TASK_WORKSPACE_MAX` (default `200`; a value that is not a positive
  integer means the default) caps the task workspaces in one group dir. Only
  task directories (UUID names) count; temporary directories do not.
- The cap applies only to creating a new workspace. A task whose workspace
  already exists is never refused, and nothing is removed to make room.
- There is no byte quota.
- [Workspace cleanup](workspace-cleanup.spec.md) works on `instances_root`.
  Task workspaces live inside an instance directory, so they are in scope for
  that cleanup once the instance is `terminated`, under its WIP rules (3.5
  there). The only other removal is the TTL of a finished task (3.8); the count cap
  never evicts.

## 3.4 Validation and failure reasons

Validation reads only and never writes. A failed prepare leaves the workspace
tree unchanged (including `.git/config`). After validation succeeds on an
existing workspace, the channel may update `core.hooksPath` when needed (3.2
step 4). In order: the workspace is a real directory
(not a symlink) whose real path is directly under the real workspaces root;
`.git` is a real directory and `git rev-parse --absolute-git-dir` names it;
origin is set exactly once and equals the expected URL (for a github.com repository,
a plain credential-free `https://github.com/{owner}/{repo}` with an optional `.git` whose
owner and repository differ only in letter case also matches; another scheme, port or
host, a query, fragment, trailing slash or extra segment does not, and Gitea compares
exactly); HEAD is
`refs/heads/<branch>` (an unborn branch is fine). The workspaces root itself
must be a real directory that resolves to `<real group dir>/task-workspaces`.

When HEAD is not the task branch, one more read decides the reason: the commits of
`refs/heads/<branch>`, and of a detached HEAD, that no remote-tracking ref reaches
(`git rev-list <ref> --not --remotes`). Any such commit is work that exists only in this
workspace, so the prepare is refused with `env_workspace_unpreserved_commits`, naming the
branch and up to ten commit SHAs. Without any, the reason is `env_workspace_branch_mismatch`.
The workspace is never reset, switched, archived or deleted either way. When HEAD is the task
branch the workspace is reused as it is: the branch stays checked out and its unpublished
commits stay reachable.

Every reason is in `ENV_BLOCK_REASONS`: the task is **blocked**, never
**failed**, maps to the `environment` class and spends no attempt.

| Reason | When |
| --- | --- |
| `env_workspace_unconfigured` | The agent group dir is unknown, or the task has no repository URL |
| `env_workspace_permission` | Creating or reading the workspace fails with `EACCES`, `EPERM` or `EROFS` |
| `env_workspace_invalid` | Not a directory, a symlink, resolves outside the root, not a git repository, or a malformed task id |
| `env_workspace_remote_mismatch` | Origin missing, different or set more than once, or a URL with credentials. The error names both URLs (without credentials) and, for GitHub, that letter case alone may differ |
| `env_workspace_branch_mismatch` | HEAD is not the task branch (another branch, or detached) |
| `env_workspace_unpreserved_commits` | HEAD is not the task branch (another branch, or detached) and commits of the task branch or of a detached HEAD are on no remote-tracking ref. The error names the branch and the SHAs |
| `env_workspace_limit` | A new workspace would exceed `ARGUS_TASK_WORKSPACE_MAX` |
| `env_workspace_prior_unverified` | A retry would start empty but an earlier attempt on another instance is not proven to have left nothing (3.7) |
| `env_workspace_prior_unavailable` | Such an attempt checkpointed unpublished work that this node cannot restore (3.7); cleared only by restoring it, or by an operator resolution against published work |

A missing repository lease keeps `env_repository_unavailable`; the workspace
step does not run then. An existing origin URL with userinfo is reported as
"origin carries credentials", not echoed.

## 3.5 Ownership on the task read

`GET /tasks/{id}` (`TaskRead`) carries `workspace`, derived from the task's newest
attempt row, or null when the task has no attempt:

- `owner_agent_id`: the worker that holds the current workspace, the `agent_id` of
  the newest attempt.
- `owner_node_id`: the node the owner last reported on heartbeat
  (`ARGUS_NODE_ID`, else its hostname), or null when it never reported one. The
  agent's `runtime` carries it, so the API knows where the workspace lives without
  reading the worker's filesystem.
- `owner_status`: whether the owner is still there, from its stored state and
  heartbeat: `live` (active or draining, heard from within the loss threshold),
  `stale` (recorded live but silent past it), `ended` (gone or lost), or `unknown`
  (no agent row).
- `checkpoint`: whether the attempt's work is recoverable, from `checkpoint_state`
  ([task finalization](task-finalization.spec.md) 3.2):

| `checkpoint_state` | `workspace.checkpoint` |
| --- | --- |
| `saved` | `available` |
| `failed`, `nothing_to_save` | `unavailable` |
| `running`, none recorded, unrecognised | `unknown` |

No path rule: the response never carries a host path, the `checkpoint:<id>:<sha>`
reference or `checkpoint_detail`; the API knows no workspace path. The node id is an
identifier, not a host path. The field sits behind the task read scope. Lists and the
MCP `get_task` tool (a pass-through) show the same single-task read only. The
dashboard's task detail "Workspace" row shows the owner, its node id when reported,
and its status.

## 3.6 The continuation's WIP claim comes from git

After the workspace is prepared, the channel probes the task branch (exists? which
commits are on no remote-tracking ref?) and reports the result with
`POST /tasks/{id}/observations` as the contract's `wip` when the contract already holds a `wip`
claim or the probe finds unpublished commits. A missing branch is stated as missing; a branch
with every commit published is stated as having no unpublished commits; otherwise the claim
names the commits. It replaces an earlier agent's prose. A `wip` that is a checkpoint or
required-input reference is not a branch claim and is left alone
([task continuation](task-continuation.spec.md) 3.3).

## 3.7 Retries claimed by another instance

Workspaces are per instance directory, so a retry claimed by another instance finds none.
The claim (`ClaimedTask.prior_workspaces`, from the same attempt rows as 3.5) lists every
earlier claim row of the task across all retry generations, oldest first, ordered by claim
row (`task_attempts.id`) and excluding the current claim — not by the `attempt` number,
which restarts at 1 after an operator retry (`retry_task`). Each entry carries `attempt`,
`owner_agent_id`, `owner_node_id`, `owner_status` and `checkpoint_state` (what the worker
reported: `running`, `saved`, `nothing_to_save`, `failed`, or null for nothing reported)
and `completed` (the attempt's completion was accepted; an older server omits it, read as
false). No path, no checkpoint reference.

For a task with `repository:write`, `runTask` checks this list after the checkpoint restore
and before `prepareTaskWorkspace`, whether the workspace is missing, restored or already
present (`fencePriorWorkspaces`, read-only): an older local checkout cannot contain work a
later claim on another instance left (A, B, A), and the fence applies to attempt 1 of a
retry generation whenever earlier generations exist. A genuinely first claim (empty
`prior_workspaces`) passes, and an older server that omits `prior_workspaces` still passes
on attempt 1. Ordering and the reconciliation cutoff follow claim-row sequence (the order of
`prior_workspaces`), not `attempt` numbers. Attempts owned by this agent only advance the
cutoff when their checkpoint step ended (`saved` or `nothing_to_save`, or `failed` on a
`completed` attempt, whose work the completion already published): the checkpoint step
only runs once the fence passes and `prepareTaskWorkspace` succeeds. A claim the fence
refuses without this attempt having changed anything holds no work: no workspace was
created here, the workspace equals the verified checkpoint it just restored, or an older
workspace is proven clean and fully published (`checkWorkspaceClean`). Its block carries
`workspace_refused`, and the server records `nothing_to_save` with the claim end in the
same transaction ([task finalization](task-finalization.spec.md) 3.3); an older server gets
the same state from a `running` then `nothing_to_save` report, which a worker sends only
after the block: while the claim is open the server refuses a report with 409 `claim_open`
and records nothing. The next attempt is not
fenced by it, with no operator attestation. A refusal that leaves a workspace with
unproven or unpublished work records nothing, and an attempt that did real work and ended
without a checkpoint is still refused by its existing reason. Claim rows older than a reconciled one
are ignored (same-instance behaviour is unchanged). A claim that died, was blocked or was
released before its checkpoint ended (no step, `running`, `failed`) proves nothing and
fences nothing off; a `failed` step on a `completed` attempt is an audit note and does not
block ([task checkpoint](task-checkpoint.spec.md) 3.3). Each claim row after the cutoff by another agent must be proven empty,
and the only proof is a recorded `nothing_to_save` state — reported by that worker
after checking the workspace is clean and fully published (including completed
attempts and hosts without a checkpoint store), or attested by an admin for an
ended, unreported attempt whose owner is no longer live
([task finalization](task-finalization.spec.md) 3.3.1). An attempt released early (a quota
requeue, a timeout) can be claimed again before its worker's checkpoint report lands, because
the report needs the claim to have ended first. When every unproven row has no step or a
`running` one, the channel reads the rows again (`GET /tasks/{id}/prior-workspaces?attempt=N`,
35 times, `priorRecheckMs` apart: 70 s, past the 10-40 s an old worker takes to save after
its claim ended) and fences on the fresh rows; only a step still unreported after that
blocks. The wait ends at once when no unproven row is still unreported or `running`. When a
re-read shows a foreign row newly `saved`, the channel re-runs the checkpoint restore
([task checkpoint](task-checkpoint.spec.md) 3.4) with the same options, then fences with its
proof: a restore that succeeds resumes the prior work, one that fails returns its own
refusal (conflict, invalid, unavailable) and replaces nothing. The restore is not re-run
when the saved rows did not change. The wait runs inside the claim, whose heartbeat keeps
the lease alive; a prior row that stays `running` forever (a worker that died) delays the
block by the full window. Otherwise nothing is created and the task is blocked, spending no
attempt, with the attempt, owner, node, status and checkpoint step named:

- `saved`: `env_workspace_prior_unavailable`. Its checkpoint is not in this node's store
  ([task checkpoint](task-checkpoint.spec.md) refuses foreign-node checkpoints). The one
  way out besides restoring it is the audited operator resolution: the node that holds the
  bytes verifies that a published commit covers them (task checkpoint 3.4.1) and the admin
  attest route then records `nothing_to_save` for that attempt (task finalization 3.3.1).
  On the node that holds it, an older checkpoint replaced by a newer one saved at the
  published commit can instead be superseded (task checkpoint 3.4.2); the restore proof then
  lists its attempt.
  The fence itself is unchanged and trusts nothing but the recorded step. A preserved
  workspace does not substitute for the checkpoint's bytes, so it never clears this row.
- `failed` (unless the attempt's own structured completion was accepted, which is the
  durable proof its work was published), `running` (never finished, so stale), not reported, or a server that sends no
  list on attempt > 1 (passes only when a workspace already exists or was restored, the
  legacy reuse): `env_workspace_prior_unverified`. Unknown is never reported as absent.

Recovery is only through supported inputs: a verified checkpoint in this node's store
(restored before the fence, byte-checked by its manifest), or the work published from the
other instance. A successful `restoreTaskWorkspace` (`restored` or `already_present`)
carries a `RestoreProof` (task, repository, node, checkpoint id, manifest digest,
manifest attempt, equivalent attempts, superseded attempts and, native only, contained
attempts) into `fencePriorWorkspaces`; it
reconciles the foreign `saved` rows whose attempt is the restored manifest's, one the proof
lists as a byte-identical checkpoint (saved by a later attempt after restoring it), or one it
lists as superseded by an audited record whose bytes still verify (task checkpoint 3.4.2),
or one whose verified older work the restored head holds whole (task checkpoint 3.4,
contained attempts), never by row order alone, and whose
reported `owner_node_id`, when present, is the proof's node. Rows carry no checkpoint id,
so a proof reconciles at most one foreign `saved` row per attempt number: if a retry
generation reused an attempt and two foreign `saved` rows match, which one's bytes were
restored is unknown and the proof reconciles neither. The proof stays
pinned to the continuation's expected checkpoint; a newer checkpoint with different bytes
is never trusted. `hasLocalWork` alone does not reconcile a
foreign `saved` row; a mismatched task, repository, node, attempt, id or digest, a row
owned by another node, an ambiguous attempt, or a newer saved row the proof does not
list, stays `env_workspace_prior_unavailable`. Nothing is copied, reset or deleted, and the fence
never writes, so concurrent attempts and stale leases cannot overwrite anything.

A `code_review` attempt reviews a PR head the forge already holds, so that commit is
published even after a squash merge deletes the branch. When the task input names `pr` and a
full `head_sha`, the channel's clean check counts commits reachable from that head as
published only if `git ls-remote origin refs/pull/<n>/head` shows the head itself, or a
descendant this workspace holds. An unreachable forge, a different head or a commit
beyond it (a reviewer's own) is no evidence and stays `unpublished_commits`, so the
fence keeps refusing.

A review whose earlier attempt ended on another instance needs no checkpoint either, when
its head is published: on attempt > 1 the channel runs `git ls-remote` for the task
branch and `refs/pull/<n>/head`, and if both equal the full `head_sha` of the input
there is nothing the other instance can hold that the forge lacks, so unproven prior
rows (`failed`, `running`, not reported) no longer block. A branch or PR head that is
missing, differs, or cannot be read (unreachable forge, credentialed URL, bad input)
proves nothing and the rows still block as `env_workspace_prior_unverified`; a `saved`
row still gives `env_workspace_prior_unavailable`.

## 3.8 TTL of a finished task's live workspace

Decided by Pedro Moraes on 2026-12-03. The global admin setting
`task_workspace.retain_days` (integer 0-365, default 7, 0 turns the TTL off;
[settings](settings.spec.md) 3.16) is the number of days a workspace may outlive its
task's terminal state (`succeeded`, `failed`, `cancelled`). The loop
`task_workspace_retention` (`fleet/task_workspace_retention.py`, hourly, actor
`system:task-workspace-retention`) reads it at the start of each pass and walks every
nanoclaw pool's `instances_root` for
`<instance id>/groups/<folder>/task-workspaces/<task uuid>`. A symlink on that path is
skipped, and only that one directory is ever deleted.

- The clock is the time the task has been terminal: `tasks.updated_at` older than
  `now - retain_days`, the rule `archive_matching` and `workspace_recovery.retain_days`
  use. There is no new column. A task that is not terminal, including one that left
  a terminal state for a retry, is left alone until it is terminal for that long again.
  A directory whose id is not a task of this install is left alone.
- Clean and fully published: the workspace is deleted and `task.workspace_expired` is
  recorded with reason `clean`.
- Unpublished work (the definition of termination preserve: local commits on no
  remote, staged, unstaged or untracked files): the existing preserve path runs
  first. Only after it succeeds and the preservation reads back verified is the live
  workspace deleted, with reason `preserved` and the preservation id. The preserve's own
  prune of the recovery store still applies; this loop deletes no preservation.
- Preserve unavailable (no `workspace_recovery_dir`, no attempt of the task on that
  instance) or failed: the workspace stays and `task.workspace_expiry_deferred` is
  recorded once per reason with `unpublished_no_preserve`. Unpublished work is never
  destroyed.
- A workspace that cannot be read or proven clean stays and is reported as
  `unreadable`.
- `ARGUS_TASK_WORKSPACE_MAX` is a creation cap only; nothing is evicted to make room
  under it (3.3).

Native workers. The API may not share a native worker's filesystem, so the worker
sweeps its own registered root, `<workspaces_root>/<instance id>/task-workspaces`
(`argus_worker/workspace/retention.py`), and Argus only judges:

- When: before a claim, at most once an hour (`NativeAttemptHooks.on_idle`, called
  by the claim loop). The worker runs one attempt at a time, so no attempt of it
  overlaps the sweep. A non-blocking `flock` on
  `<group>/.argus-task-workspace-retention.lock` keeps two processes on the same
  instance directory from sweeping at once; a held lock skips the pass.
- Judge: `POST /agents/me/workspace-retention` with up to 200 task uuids answers per
  id, in one database snapshot with the database clock: `unknown` (no such task, or
  no worker agent in the caller's scope ever leased it: the scope is the caller's
  worker name and, when the caller has reported a `node_id` in its `runtime`, any
  worker agent on that same `node_id`, since host-supervised native workers rotate
  agent names across restarts while reusing the same node's instance directories),
  `keep` with `disabled`,
  `not_terminal`, `leased`, `checkpoint_running` (an attempt's checkpoint step is
  `running`) or `not_expired`, or `expired` with the project repository. Only
  `expired` is acted on; a non-worker caller gets 403.
- Proof on the worker, each failing closed: the root and the workspace are real
  directories (no symlink) that resolve inside the group directory; the workspace is
  not a mount point, holds no mount (`/proc/self/mountinfo`; unreadable means
  `unreadable`) and does not enclose the checkpoint or recovery store (`protected`);
  `check_workspace_clean` proves the origin is the task repository and there are no
  local-only commits, staged, unstaged or untracked files (else `unpublished`), and
  anything it cannot read or prove is `unreadable`. The worker does not preserve:
  unpublished work stays until an operator uses the existing paths (3.11).
- Race: right before removal the worker asks again for that one task and keeps the
  workspace unless it is still `expired` (a retry claimed it, a checkpoint started).
  It never asks about a task it holds.
- Removal: the workspace is renamed to `.ttl-expired-<task uuid>-<hex>` in the same
  directory, then deleted. A crash leaves the workspace untouched or a tombstone the
  next pass deletes. Nothing outside that one directory is touched: checkpoints,
  preservations and archives stay.
- Audit: `POST /agents/me/workspace-retention/report` records
  `task.workspace_expired` (`clean`) or `task.workspace_expiry_deferred`
  (`unpublished`, `unreadable`, `protected`, `remove_failed`), each with
  `source_worker`, once per reason, for tasks in the caller's scope only. A lost
  report leaves the removal standing.

## 3.8.1 Dependency and tool caches of terminal tasks (native workers)

Installed environments dominate a native worker's disk (an inventory found 163 GiB
of `.venv` and 25 GiB of `node_modules` in task workspaces), and the TTL keeps them
for days. The same pass, under the same lock and only between claims, reclaims them
much earlier (`argus_worker/workspace/cachereclaim.py`).

- When: the verdict of 3.8 carries `caches_reclaimable` (with the project repository)
  when the task is terminal, holds no lease, no attempt's checkpoint step is
  `running`, an attempt ran in the caller's scope (same worker name or same
  `node_id`), and either the task has `repository:write` and the newest attempt in
  scope ended its checkpoint step `saved` or `nothing_to_save` (the preservation
  finished), or the task does not have `repository:write` (no checkpoint step runs
  for it) and its newest attempt in scope did not record a `failed` or `running`
  checkpoint step. It does
  not depend on the age or on `retain_days` (0 turns the TTL off, not this).
  `unknown` never carries it. The worker re-asks for that one task right before the
  first removal and keeps everything unless the flag still holds. Held tasks are
  never asked about. Checkpoints exclude ignored files, so a cache is never part of
  what a retry restores; the retry reuses the same checkout and installs again.
- What: a directory is reclaimed only when its own content proves it, never by name:
  - a Python environment: a regular `pyvenv.cfg` with a `home =` line, with a
    tracked Python manifest or lock (`pyproject.toml`, `uv.lock`, `poetry.lock`,
    `requirements*.txt`, ...) in its directory or above;
  - `node_modules` holding a package manager's install marker
    (`.package-lock.json`, `.modules.yaml`, `.yarn-integrity`, `.yarn-state.yml`),
    with a tracked `package.json` beside it and a tracked lockfile there or above;
  - a tool cache holding a regular `CACHEDIR.TAG` with the standard signature.
  A standard `CACHEDIR.TAG` alongside `pyvenv.cfg` (as `uv` writes in `.venv`) or
  alongside a `node_modules` install marker corroborates that environment instead of
  making it `ambiguous`; the directory keeps its stricter environment kind so its
  tracked manifest or lockfile is still required.
- Proof, each failing closed and counted in `skipped` by reason: the workspace
  passes the checks of 3.8 (real directory under the root, no protected store, and
  `check_workspace_clean` proves the origin and reads the repository; unpublished
  work is fine, it stays); the cache holds no tracked file (`tracked`); the
  repository's own rules ignore it (`not_ignored`); it is a real directory reached
  without a symlink (`symlink`); it is on the workspace's device with no mount at
  or below it (`mount`); it holds no non-empty credential file such as `.npmrc`,
  `.pypirc`, `.netrc`, or credential directory such as `.ssh` (`credentials`; an
  empty 0-byte regular file holds no credential); and it holds no nested repository
  (a `.git` directory or non-empty `.git` gitfile; a 0-byte regular `.git` sentinel
  is not a repository), does not prove both `python_env` and `node_modules` at once,
  and has its marker and tracked manifest (`ambiguous`).
  Discovery is bounded (depth 8, 20,000 directories, 20 workspaces per pass) and
  never enters `.git`, a nested repository, a mount, or `.argus` / `.argus-delegate`.
- Removal: each cache is renamed into `<group>/.argus-cache-reclaim/<task uuid>-<hex>`
  (outside the workspace, so the TTL never sees a half-deleted cache as local work)
  and then deleted; the next pass deletes what a crash left there. A workspace with
  nothing left is not scanned again until its directory or git index changes.
- Mode: `ARGUS_WORKER_CACHE_RECLAIM` is `on` (default), `dry_run` (report what
  would go, remove nothing) or `off`; any other value fails worker start.
- Audit: `POST /agents/me/workspace-retention/caches` records
  `task.workspace_caches_reclaimed` with `source_worker`, the outcome (`reclaimed`,
  `dry_run`, `kept`, `unreadable`, `remove_failed`), allocated `bytes`, up to 64
  `paths` and the `skipped` counts, once per distinct result, for tasks in the
  caller's scope only.
- Not covered: NanoClaw instances (their workspaces are on the host) and caches
  outside task workspaces; the [dependency cache](dependency-cache.spec.md) is
  separate.

## 3.9 Byte quota, executor probe and P4

- There is no byte quota per workspace or per group: the count cap is enough. Disk
  pressure on terminated instances stays with [workspace
  cleanup](workspace-cleanup.spec.md) 3.7. On a native worker, opt-in [disk
  pressure](disk-pressure.spec.md) may run the 3.8.1 cache reclaim and the 3.8
  sweep sooner, never with a shorter TTL.
- `env_executor_auth` stays reserved and stays with [failure
  classes](failure-classes.spec.md). This spec adds no check.
- P4, resume across nodes, stays with [task checkpoint](task-checkpoint.spec.md).

## 3.10 Cross-instance recovery

Operator import of a saved checkpoint or preservation into this node's store ([task
workspace recovery](task-workspace-recovery.spec.md)) satisfies `saved` rows when a
fencing proof is present. The publish and admin attestation paths are unchanged.
Unproven rows and `failed` still follow 3.7.

## 3.11 No archive or publish fallback

A refused workspace waits for an operator. There is no host-side push (no grant for
new refs) and no archive at the recorded path. The operator uses the existing paths:
checkpoint restore, preserve and restore, admin attest (API and MCP; the dashboard
stays read-only), and `resolveStaleCheckpoint` plus attest with resolution evidence.
There is no new operator command and no automatic push or archive.

# 4. Open Questions

None. The executor probe and P4 remain with failure classes and task checkpoint (3.9).

# 5. Constraints

- Single node ([single-node](single-node.spec.md)): local filesystem only, no new
  service, no schema change.
- No network call and no credential in the host step.
- Never delete or rewrite existing workspace content, except the TTL (3.8), which
  deletes only after the work is published or verified preserved, and the cache
  reclaim (3.8.1), which deletes only proven, ignored, regenerable caches.
- English only, no secrets in the repository or in `.git/config`.

# 6. Implementation Consequences

- `integrations/nanoclaw/argus-workspace.ts`: `taskWorkspacePath`,
  `taskWorkspaceContainerPath`, `taskBranch`, `maxWorkspacesFromEnv` and
  `prepareTaskWorkspace`, with `argus-workspace.test.ts` (real git, no network).
- `integrations/nanoclaw/argus.ts`: `runTask` runs the workspace step after the
  repository preflight and before the continuation preflight. The new
  `workspaceRoot` option defaults to `argusGroupDir`. The prompt gains the
  `Workspace:` line.
- `install.sh` copies the module and its test; `provision.sh check` runs the test.
- `packages/core/src/argus_core/tasks.py`: the six reasons join
  `ENV_BLOCK_REASONS`. The dashboard inbox has a label for each.
- [Failure classes](failure-classes.spec.md) 3.3 lists the workspace check.

- `apps/api/src/argus_api/fleet/task_workspace_retention.py`: the TTL loop, wired in
  `main.py` as `task_workspace_retention`; setting `task_workspace.retain_days` in the
  settings registry and the dashboard Settings Tasks tab ("Task workspaces" card).
- `apps/worker/src/argus_worker/workspace/retention.py`: the native worker sweep,
  run from `NativeAttemptHooks.on_idle` before each claim (`loop.py`); the two
  `/agents/me/workspace-retention` routes and `native_verdicts` / `native_report` in
  `task_workspace_retention.py`; the wire models in `argus_core/fleet.py`.
- `apps/worker/src/argus_worker/workspace/cachereclaim.py`: the cache reclaim (3.8.1),
  run by the same sweep; `ARGUS_WORKER_CACHE_RECLAIM` in `config.py`; the
  `/agents/me/workspace-retention/caches` route and `native_cache_report`.

## Verification boundary

- Commands: `uv run pytest -q -p no:cacheprovider apps/api/tests/test_project_repository.py`; `uv run pytest -q -p no:cacheprovider apps/api/tests/test_task_workspace_retention.py apps/api/tests/test_settings.py`; `uv run pytest -q -p no:cacheprovider apps/worker/tests/test_workspace_retention.py apps/worker/tests/test_workspace_cachereclaim.py apps/worker/tests/test_loop_hooks.py apps/worker/tests/test_real_api.py`; `make test` also runs `integrations/nanoclaw/argus-workspace.test.ts` (real git, no network) and `argus-task-signals.test.ts`.
- Verified: unit and fixture level; the workspace preparation, the native TTL sweep and the cache reclaim run against real git on local temporary repositories, with a fake database clock and an injected mount table.
- Not verified: remote forges and real clones over the network, a full worker image on a disposable node, a real bind mount inside a workspace, caches made by real package manager installs (the fixtures write their markers), real harness CLIs, and production.
