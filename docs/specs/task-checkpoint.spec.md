---
status: implemented
created: 2026-10-29
updated: 2026-12-13
---

# Task checkpoint: keep a task's unpublished work across attempts and workers

# 1. Purpose and Scope

When an attempt of a `repository:write` task ends without success, its task
workspace ([task workspace](task-workspace.spec.md)) may hold work nobody pushed:
local commits, staged and unstaged changes, untracked files. A later attempt that
runs in another worker instance has a different group directory and would start
empty. This spec covers P4 of
[worker efficiency](../drafts/2026-10-24.worker-efficiency.draft.md) for the
workspace: the NanoClaw channel saves that work to a node-local, hash-verified
checkpoint and restores it into the next attempt's workspace before any model
starts, or blocks the task with a typed reason. A host path or a continuation note
is not a transfer; only a checkpoint that passes validation is.

A checkpoint reaches another instance only if both read the same store directory
with the same node id. Under the `nanoclaw` runtime Argus mounts no shared store
into host containers, so in practice a checkpoint serves retries on the instance
that wrote it (see 3.8).

The scope is `integrations/nanoclaw/argus-checkpoint.ts`, its calls in
`runTask` and the claim loop, and the `env_checkpoint_*` block reasons.

# 2. Non-Goals

- No automatic cross-node transfer. Workers never import checkpoints; a checkpoint
  from another node is refused unless an operator rewrote `node_id` through an
  authorized transfer ([task workspace recovery](task-workspace-recovery.spec.md)).
- No resume of the engine's session transcript, and no claim that an engine
  resumes. This spec moves files and commits only.
- No account rotation or credential handling. Account switching stays separate
  from session continuity ([account selection](account-selection.spec.md)).
- No fetch or push, and no git host credential in the checkpoint module. The one
  network read, the published head that supersession needs (3.3), is the
  channel's forge API call through the gateway, made before the checkpoint
  module runs.
- No cleanup of live workspaces, no deploy, no operation on live instances.
- No encryption at rest beyond file permissions (3.6).

# 3. Decisions Made

## 3.1 Store and layout

The store is a directory on the node, set by `ARGUS_CHECKPOINT_DIR` (or the
`checkpointRoot` option). Unset means checkpoints are off: nothing is saved or
restored. Neither `install.sh` nor `provision.sh` sets it; a pool's `env` can. The
host launcher sets it for a native worker to `<Argus home>/checkpoints` (mode `0700`)
and records it as the `worker` pool's `checkpoint_dir`
([native worker](native-worker.spec.md) 3.3); `argus-worker` saves and restores with
the same layout and calls (`argus_worker.workspace.checkpoint`).
Set `ARGUS_NODE_ID` with it: the hostname of a host container is its container id,
which changes when the container is recreated. The store root and each task
directory must be real directories owned by the worker user with no group or
other access; a symlink or a wider mode is `env_checkpoint_invalid`.

`<store>/<task id>/<checkpoint id>/` holds `manifest.json`, `work.bundle` (a git
bundle of the task's own refs, when HEAD exists: `refs/heads/<task branch>` and `refs/stash` when
it exists; never other branches or remote-tracking refs of the clone), `staged.patch` and `unstaged.patch`
(binary, byte-exact, with full-length object ids, 3.2), and one copy per untracked file. A checkpoint is complete
only once its manifest exists: it is written in a temporary directory and renamed.
A directory without a manifest is ignored by restore and is never trusted.

## 3.2 Manifest and identity

The manifest records the format, task id, branch (`argus/task-<8hex>`), repository
URL (no credentials), node id (`ARGUS_NODE_ID`, else the hostname), attempt, HEAD,
the list of staged, unstaged and untracked paths, and the size and sha256 of every
file. Its own sha256 is the checkpoint reference
`checkpoint:<id>:<manifest sha256>`.

The manifest `format` is 2. Patches are written with `--full-index`: git otherwise
abbreviates object ids to a length that scales with the object count of the repository
that produced them, and a restore always rebuilds in a fresh repository, so the same work
would regenerate to different bytes. Format 1 manifests (abbreviated ids) are still
accepted and stay verifiable: their files are checked against the manifest hashes like
any other, and the rebuilt workspace is compared with the stored patches after dropping
the object ids from the `index` lines (path, mode, hunk and binary payload still have to
match byte for byte). Stored checkpoints are never rewritten. Any other format is
`env_checkpoint_invalid`. The resolution record keeps its own format (1). Rebuilt
tracked files have group/other write bits cleared: git materializes them
through the restoring process's umask, which would otherwise leak into the
restored tree.

Restore verifies, in order: the manifest parses and is within limits; every file
exists with the recorded size and hash; task id, branch, repository URL and node id
equal the destination's; every path is relative, free of `..` and `.git`, and
every symlink target stays inside the workspace; when an expected reference is
given, its manifest digest matches. Any failure blocks.

Save, restore and supersession also require an existing workspace to have exactly
one origin, matching the task's repository URL. Both the origin and the recorded
repository URL match as the task workspace's origin does
([task workspace](task-workspace.spec.md) 3.4): for a github.com repository, the
same credential-free `https://github.com/{owner}/{repo}` in another letter case or
without `.git` matches, so a checkpoint saved before the preflight adopted GitHub's
spelling still restores; Gitea compares exactly. Neither the origin nor the manifest
is rewritten.

## 3.3 Save

After an attempt that did not complete, and after its session closed, the channel
checkpoints the workspace if the task has `repository:write`. A clean workspace or
a missing one saves nothing. Saving is best effort: a failure is logged and never
changes the attempt's outcome. A `failed` step on an attempt whose structured completion
was accepted never fences a later claim: the server marks that claim row `completed`
in `prior_workspaces` and records a `task.checkpoint_failed_after_completion` audit event
(the row keeps `failed` as the audit record), because the completion already published the
work. A `failed` step on an attempt that did not complete still blocks. It is read-only on the workspace (git is run with
hooks, fsmonitor, background maintenance and auto-gc disabled, so no detached
git process can mutate `.git` while the workspace is being read).

Git runs on the host, but the workspace's `.git` is written by the worker, and
flags such as `--no-ext-diff` do not stop `git diff` from running a
`filter.<name>.clean` command. So before git touches a workspace, at save and at
restore, its `.git/config` must contain only keys on an allowlist of inert
settings (core basics, remote, branch, user, and similar). It must have no
`commondir` and no object alternates. Anything else, such as `filter.*`, `diff.*`,
`gpg.*`, `include.*`, `core.worktree` or `core.pager`, is `env_checkpoint_invalid`
and git is not run. A workspace set up with `git lfs install --local` is
therefore refused.

A nested repository, which git lists as an untracked directory, is not copied:
its directory is recorded in the manifest's `skipped_nested`, and the rest of the
work is saved.

A clean workspace by itself supersedes nothing: it cannot tell work that was
published from work that was lost. A checkpoint is superseded only with a
publication proof, `supersedeCheckpoints` with `published: {repositoryUrl,
taskId, branch, nodeId?, sha}`, where `sha` is the full commit id of the task
branch's head on the forge. The channel reads it with the forge API (`GET
branches/<task branch>`, the scoped client the repository lease already
authorizes) after the session ends and before the repository lease is released,
and only when the task has a checkpoint directory. The workspace's own
`refs/remotes/origin/*` is not a proof: the worker writes it. When the attempt
then saves nothing because the workspace is clean, the channel passes the proof;
without one, nothing is removed. Supersession is best effort: its result is
logged and never changes the attempt's outcome or its checkpoint report.

Under the task's lease (3.5), supersession refuses (`env_checkpoint_invalid`) a
proof whose task, repository, branch or node differs from the call's, or whose
sha is not a full lowercase commit id. It then observes the workspace: it must
pass the same identity and git config checks as a save, be clean (no staged,
unstaged or untracked path, no commit outside the remote-tracking refs) and sit at the
proof's sha, else `env_checkpoint_conflict` and nothing is removed. Each complete
checkpoint is then judged on its own and removed only when the published commit
provably holds everything it carries:

- it passes the restore verification (3.2) for this task, repository and node;
  an invalid or foreign-node checkpoint is retained;
- its own refs in the bundle, `refs/heads/<task branch>` (which must equal the manifest
  head) and `refs/stash` when present, are the published commit or its ancestor. Other refs
  an older bundle carries (remote-tracking branches of other tasks, other local branches)
  are not its work and are not judged; a checkpoint is never resolvable by them alone;
- the checkpoint, rebuilt in a temporary directory inside the store, has for each
  staged, unstaged and untracked path the published tree's entry (mode and blob
  id, or absence for a deletion; binary files and symlinks included) in its
  working tree, and for each staged path also in its index, so staged content that
  differs from the published content is retained even when the working tree
  matches.

Sensitive files and nested repositories the save skipped (3.6) are not in the
checkpoint, so removing it loses none of them; they do not affect the decision.
Anything retained is listed with its reason. A removal renames the checkpoint
directory to a hidden `.superseded-<id>` name, which restore and retention
ignore, and then deletes it; a later run deletes a leftover tombstone. A replay
supersedes nothing and succeeds. A newer checkpoint written by another holder
under the same lease is judged independently and stays unless it is covered too.

## 3.4 Restore

A worker saves its checkpoint only after its claim ended, 10-40 s after a lease expired,
so a retry claimed right after an expiry can find the store still empty. The claim then
waits for the prior row to turn `saved` (up to 70 s, [task workspace](task-workspace.spec.md)
3.7) and re-runs this restore once when it does.

For attempt 2 or later, before the workspace step, the channel restores the newest
valid checkpoint of the task into `<group>/task-workspaces/<task id>`:

- No checkpoint: nothing happens, the workspace step creates a fresh workspace,
  unless the continuation `wip.ref` names a `checkpoint:<id>:<sha256>`: that exact
  checkpoint is then required (id and manifest digest) and a missing one is
  `env_checkpoint_unavailable`, so a retry on another node blocks instead of
  starting over.
- The workspace already equals the checkpoint: no-op (idempotent). Equal means the
  same HEAD and path sets and the same content: the staged and unstaged patches
  regenerate to the recorded hashes (format 1: to the stored patches, object ids
  aside, 3.2) and each untracked file or link is identical.
  The same paths with different bytes are `env_checkpoint_conflict`. Both a restore
  and this no-op return a `RestoreProof` receipt for the prior-workspace fence
  ([task workspace](task-workspace.spec.md) 3.7). The receipt also lists
  `equivalentAttempts`: the attempts of the other complete checkpoints in the store that
  verify for this task, repository and node and hold byte-identical work (same HEAD, file
  digests and change sets; only id, attempt and time differ), such as the one a later
  attempt saved right after restoring this one. A checkpoint that fails verification or
  differs in any byte is not listed. It also lists `supersededAttempts`: the attempts of
  older checkpoints that carry a valid supersession record (3.4.2) whose successor is the
  restored checkpoint, an equivalent one, or another such superseded checkpoint.
  The native worker also lists `contained_attempts`: the attempts of older checkpoints
  (lower attempt, id and creation time) that verify for this task, repository and node and
  whose whole work the restored checkpoint's head holds, by the supersession check (3.3)
  against that head in place of a published commit: every bundled own ref (task branch,
  stash) is an ancestor of it and every staged, unstaged and untracked path is byte-equal,
  in index and tree, to its entry there. This is the draft a later attempt restored,
  committed unchanged and saved again before publishing. The older checkpoint stays in the
  store as audit evidence, nothing is published or claimed published, and any failure
  (missing or damaged bytes, a rebased-away commit, a stash, one changed byte, an omitted
  path) leaves the attempt unlisted.
- The workspace is absent or clean at the checkpoint's base (no local commits, no staged,
  unstaged or untracked changes, HEAD at or behind the checkpoint's head): the restored
  repository is built in a temporary directory, verified against the manifest
  (HEAD, staged, unstaged and untracked sets, and their content hashes) and swapped in
  atomically: the old directory is moved aside, the new one renamed into place, then the
  old one dropped (put back if the rename fails). Git-ignored files of the old
  directory go with it; a checkpoint never captured them.
- The workspace holds different work (a local commit, a stash, a staged, unstaged or
  untracked change, or a HEAD that is not the checkpoint's head or its ancestor), or is on another branch:
  `env_checkpoint_conflict`. Nothing is replaced, merged or reset. This includes
  a checkpoint whose work a later attempt published but that was not superseded
  (no proof, or not provably covered, 3.3).

The restore never uses the wrong branch: HEAD is set to the task branch before
anything is applied, and the final state is compared with the manifest.

## 3.4.1 Resolving a stale saved checkpoint

A `saved` checkpoint whose bytes are unreachable from the claiming node keeps fencing the
task ([task workspace](task-workspace.spec.md) 3.7) even after its work was published.
`resolveStaleCheckpoint` is the bounded operator path, run on the node that wrote the
checkpoint with a `PublicationProof` from a host-side forge read (the same shape as
supersession; no new network code). Under the task's lease it requires, all of:

- the checkpoint named by its exact `checkpoint:<id>:<sha256>` reference verifies (manifest
  digest, files, task, branch, repository and node); a missing, incomplete, corrupt,
  foreign-node or foreign-repository checkpoint fails closed;
- the proof is for this task, repository, branch and node, and its commit is in the task
  workspace's history;
- that commit holds all of the checkpoint's work, by the supersession check: every bundled
  own ref (3.4 bundle scope) is an ancestor of it (the manifest head resolves in the published history, such as
  a merged PR's commit) and every staged, unstaged and untracked path is byte-equal, in
  index and tree, to the published entry.

Proof scope: only the checkpoint's own work is judged (its task branch and stash refs, and
its changed paths). Before this scope, a bundle held every ref of the clone, so a workspace
with other tasks' remote-tracking branches could never resolve (`refs/remotes/origin/argus/
task-02badd64 is not in the published commit`). Resolution neither widens nor narrows the
proof for a checkpoint whose own refs or paths are unpublished: it stays `env_checkpoint_conflict`
naming the ref or path.

Known limit (measured, task e16d485e): the store keeps one workspace per task, and a restore of
any older attempt returns `already_present` with the newest checkpoint's proof (`manifestAttempt`
6 for attempts 1 and 2, `equivalentAttempts` empty). The caller's fence compares each saved
row's attempt with `proof.manifestAttempt`, so an older `saved` row never receives its own
proof; this module reconciles an older attempt only by byte-equal work (`equivalentAttempts`),
by an audited supersession record (3.4.2, `supersededAttempts`) or, in the native worker, by
work the restored head provably contains (`contained_attempts`), never by row order.
Resolving each stale checkpoint by its own reference (above) applies when the published commit
holds all of its work; supersession (3.4.2) applies when a newer checkpoint saved at the
published commit replaced it.

Anything unverifiable or unpublished is `env_checkpoint_*` and changes nothing. The actor
and reason are recorded and are never evidence: without a proof the call fails. On success it
writes `resolution.json` beside the manifest (checkpoint, manifest digest, published commit,
actor, reason, time) and deletes no bytes; restore skips a resolved checkpoint. The result
also carries `resolutionEvidence`: the six identifying fields of the record (checkpoint id,
manifest digest, published commit, node, task, repository; never the asserted actor or
reason) and the sha256 of their canonical JSON (sorted keys, no whitespace). The operator
posts the reference, the commit, that record and its digest to the admin attest route
([task finalization](task-finalization.spec.md) 3.3.1). The record alone is not proof (the
API cannot read the bytes): the route also requires its own forge observation that the PR
merged as that commit, and replaces the `saved` state only then.

`resolveStaleCheckpoint` has no caller in the channel yet: running it and posting its
evidence is a manual operator step, so the spec's status stays as is until a command wires it.

## 3.4.2 Superseding an older checkpoint by a newer one

A `saved` checkpoint can be replaced rather than contained by what merged: the newer
attempt rewrote a staged file, so resolution (3.4.1) correctly refuses. `supersedeOlderCheckpoint`
is the bounded operator transition for that case. It marks the older checkpoint
**superseded**, which is distinct from resolved: it does not claim the published commit holds
the older work, only that a newer saved checkpoint of the same task, at the published commit,
replaced it while the older bytes stay on disk. Under the task's lease it requires, all of:

- a `PublicationProof` for this task, repository, branch and node (as in 3.4.1), and a
  non-empty actor and reason (recorded, never evidence);
- both checkpoints named by exact `checkpoint:<id>:<sha256>` references, distinct, and both
  verify (manifest digest and every file) for this task, repository and node. A missing
  older directory is `env_checkpoint_unavailable`; a corrupt one fails closed;
- the older one is older on every axis: lower attempt, earlier id and earlier `created_at`.
  Any disagreement is `env_checkpoint_invalid`, so the transition never relies on one order;
- the newer checkpoint's head equals the published commit, and that commit is present in
  the task workspace's history; otherwise `env_checkpoint_conflict` / `env_checkpoint_unavailable`;
- the older checkpoint's own refs (task branch and stash, 3.4.1 proof scope) are ancestors of
  the published commit. A commit or stash that is not is `env_checkpoint_conflict` naming the
  ref: the older row is then the only copy of unpublished commits and stays blocking. An
  unborn head has no own refs.

The older content is compared with the published commit and the outcome is recorded in
`content` (`published`, or the first differing path), not judged: the newer checkpoint at the
published head is the work that replaced it. On success it writes `supersession.json` beside
the older manifest (task, repository, node, checkpoint, manifest digest, attempt, the newer
checkpoint's id, digest, attempt and head, published commit, branch, content, actor, reason,
time) and deletes nothing. A replay with the same references returns the existing record.

The record counts only while it still binds: restore lists the older attempt in
`supersededAttempts` only when the record's successor id and digest match a checkpoint covered
by this restore, the older checkpoint still verifies against the recorded digest, and the
attempts are ordered. Removing or damaging the older bytes, or a record edited to name another
successor, digest or format, drops the attempt and the row blocks again. A superseded
checkpoint is kept by retention and by automatic supersession (3.3) and is not counted
against `KEEP_PER_TASK`. Restore never selects one, since a newer checkpoint exists.

Measured on the two incidents: task 5fed5438 (an unborn-head checkpoint of the whole staged
tree, replaced by a newer checkpoint at published commit 8702cd5d) unblocks; task e16d485e
(an older checkpoint with a commit on its task branch that is not in the published commit)
stays `env_checkpoint_conflict`, correctly, because its row is the only copy of that commit.

Like resolution, the transition has no caller in the channel yet; running it is a manual
operator step.

## 3.5 Concurrency and leases

Save and restore of one task take a lease file in the task directory (exclusive
create, a random holder id, a TTL of 120 s). A live lease held by another holder is
`env_checkpoint_busy`, which spends no attempt. An expired lease is taken over
by whoever first creates the takeover token named after it (exclusive create),
and is replaced by an atomic rename. The lease file is never absent during a
takeover, so of any number of racers exactly one wins. A token left by a taker
that died is itself expired after the TTL and is taken over the same way. The TTL
bounds a crashed holder, not a stalled one: a holder that outlives its TTL is not
detected (see 3.8).

## 3.6 Confidentiality and limits

Files named like credentials (`.env*`, `*.pem`, `*.key`, `id_*`, `.netrc`,
`.git-credentials`, `auth.json`, `credentials*`, and anything under `.ssh`,
`.aws`, `.gnupg`, `.config/gh`, `.docker`, `secrets`) are excluded from patches and
untracked copies and recorded by name only. They are not restored; the worker
re-provisions credentials through the gateway. Files are mode 0600 and
directories 0700. Credentials are never migrated.

The list matches exact names, case-sensitively, by file name only. Other places a
secret can sit are not covered: names such as `*.p12`, `.npmrc`, `.pypirc` or
`kubeconfig`, a secret inside an innocuous file, and anything committed or
stashed. The bundle carries the task branch and `refs/stash`, so a
credential the worker committed or stashed is stored in the checkpoint. Its path
is listed in `sensitive_in_commits` when the name matches. The store is
therefore as confidential as the workspace itself.

Limit: `ARGUS_CHECKPOINT_MAX_BYTES` (default 256 MiB), at most 5000 untracked
files; over it the save fails `env_checkpoint_limit` and the workspace is left as
is. A restore is offline, so the bundle holds the full history of those refs, not
only the unpublished commits, and the limit applies to it. A
fixture with 64 MiB of incompressible history saved in about 2 s and restored in
about 1 s. With 300 MiB the save fails `env_checkpoint_limit`, after the bundle
was written to a temporary directory and removed. Each git step also has a fixed
30 s timeout, and a step that runs past it or past its output bound is also
`env_checkpoint_limit`.

Retention keeps the newest 3 checkpoints per task; older ones are removed after
the new one is written, never the new one itself.

## 3.7 Failure reasons

All are in `ENV_BLOCK_REASONS`: the task is **blocked** (the `environment` class),
and no attempt is spent.

| Reason | When |
| --- | --- |
| `env_checkpoint_unavailable` | An expected checkpoint is missing or incomplete, or it was written on another node |
| `env_checkpoint_invalid` | Hash, size, identity, path or permission validation fails |
| `env_checkpoint_conflict` | The workspace holds different work, or is on another branch |
| `env_checkpoint_busy` | Another holder has the task's lease |
| `env_checkpoint_limit` | The work exceeds the byte or file limit |

A checkpoint whose HEAD is null (no commits) with a whole tree staged is restored as
recorded: capture does not refuse it and records no base revision. Refusing would drop
legitimate unborn-branch work (3.8), and a base revision cannot be proven from a
workspace that has none; the staged tree is the work. Whether capture should also record
the revision a workspace was built from is left open, because it changes the manifest
contract and not the verification.

## 3.8 Verified capabilities and limits

Verified by `argus-checkpoint.test.ts`, with real git, disposable fixtures and two
group directories sharing only the store: commits, staged, unstaged (including
binary) and untracked work restore with identical hashes and task identity;
unborn branches, including a whole-tree staged checkpoint captured in a repository with
a different object count (and a format 1 one rewritten with abbreviated ids); a tampered
object id, a one-byte change, a mode change or a missing file never verifies; idempotent and concurrent restores; refusal of tampered,
truncated, incomplete, foreign-task, foreign-repository and foreign-node
checkpoints; a GitHub origin or recorded URL in another letter case accepted
without rewriting origin, while another repository, a Gitea case mismatch or a
second origin is refused; unsafe paths; open permissions and symlinks; conflicts; every listed
sensitive name excluded whether staged, unstaged or untracked, at any depth;
workspace git config that would run a command on the host refused at save and at
restore, without running it; three racers on an expired lease with one winner,
and takeover of a token left by a dead taker; a git timeout reported as
`env_checkpoint_limit` with no partial checkpoint; a nested repository skipped
and named. Supersession: a checkpoint saved, its work then committed and pushed
to a local bare remote standing in for the forge, and a clean failed attempt no
longer blocks a later restore once the proof is given, while without a proof
that restore is `env_checkpoint_conflict`; a proof for another task,
repository, branch or node, or a short sha, refused; nothing removed when the
workspace is dirty, ahead or not at the proof's commit; retained when the
published commit lacks a checkpoint commit, a stash, or staged, unstaged,
untracked, binary, mode or symlink content, including staged content later
edited again; superseded when staged, unstaged and untracked work, deletions and
modes are all published; foreign-node, tampered and newer uncovered checkpoints
retained; a live lease `env_checkpoint_busy` with nothing removed and an expired
one taken over; replay and an interrupted removal. Supersession of an older checkpoint (3.4.2):
the unborn whole-tree shape unblocks the fence while the content difference is recorded and
resolution still refuses; an older checkpoint with an unpublished task-branch commit stays
blocked; no proof, blank reason, another task's proof, a newer head that is not the published
commit, reversed or self references, an earlier attempt written later, and wrong pins are
refused; missing older bytes are `env_checkpoint_unavailable`, and damaged or removed bytes, or
a record naming another successor, digest, attempt or format, block again; retention keeps the
superseded checkpoint. Containment (native, `test_workspace_checkpoint.py`, task e81bdb52
reproduced with three attempts on three agents and no remote publication): an unstaged draft
restored, rebased onto a newer base and committed unchanged resumes at that commit with both
checkpoints intact and `contained_attempts == [1]`; staged and untracked work committed too
is contained; a draft edited or dropped before the commit, an omitted staged or untracked
file, a stash, a local commit rebased away, an older checkpoint claiming a later attempt, a
row of another node, a receipt for another task, node or checkpoint, and damaged older bytes
are refused and stay `env_workspace_prior_unavailable`. `argus-accounts.test.ts` verifies that a `/complete` refused by the
API (409) still saves a checkpoint, since the attempt is marked complete only
after the API accepts it.

Not verified and not promised: lease renewal for an operation longer than the
TTL; transfer between nodes or hosts; a store shared between `nanoclaw` host
containers (none is mounted); resuming an engine session; restore after the store
disk is lost. The checkpoint reference is logged but not yet reported to Argus as
a `wip` observation. The channel's read of the published head is not covered by
an adapter test.

Known limit: containment is native only (the TypeScript channel lists no
`containedAttempts`), judged only against the restored (newest) checkpoint's head, and needs
every changed byte committed unchanged; any edit before the commit still needs publication,
resolution (3.4.1) or supersession (3.4.2).

Known limit: a checkpoint is superseded only when the forge's branch head was
read and the published commit provably covers it (3.3). When the forge read
fails, the workspace is not exactly at that head (for example the worker
amended after pushing), or the published tree differs from the checkpoint's
content (later work replaced it), the checkpoint stays, and a later attempt
whose workspace differs from it is `env_checkpoint_conflict`. Removing the
task's checkpoint directory in the store unblocks it.

# 4. Open Questions

- Operator transfer covers one node and one pool store; multi-node object transport
  stays open ([task workspace recovery](task-workspace-recovery.spec.md) 4).
- Should the reference be reported through the continuation `wip` field so the
  next attempt pins the exact checkpoint?
- Should a task that finishes remove its checkpoints at once, instead of waiting
  for retention?
- Should a clean save whose head equals the published commit supersede older checkpoints
  automatically (3.4.2), instead of the operator step? A supersession chain must reach the
  restored checkpoint; a later checkpoint with different bytes and no record breaks it.
- Should the store be a shared mount for `nanoclaw` host containers, with a
  stable `ARGUS_NODE_ID` per node, so a retry on another instance can restore?

# 5. Constraints

- Single node ([single-node](single-node.spec.md)): local filesystem only, no new
  service, no schema change.
- No network call and no credential in the checkpoint module; the published head
  is read by the channel through the gateway (3.3).
- Never delete or overwrite work in a live workspace.
- English only, no secrets in the repository.

# 6. Implementation Consequences

- `integrations/nanoclaw/argus-checkpoint.ts`: `checkpointTaskWorkspace`,
  `restoreTaskWorkspace`, `RestoreProof`, `supersedeCheckpoints`, `resolveStaleCheckpoint`,
  `supersedeOlderCheckpoint`, `checkpointRef`, `parseCheckpointRef`, `isSensitive`,
  with `argus-checkpoint.test.ts`. `argus-workspace.ts` exports `defaultGit` and
  `hasCredentials`.
- `integrations/nanoclaw/argus.ts`: `workspacePreflight` restores before preparing
  the workspace; the claim loop calls `checkpointAfterAttempt` after the session
  closes and, on a clean save with a proof, `supersedeCheckpoints`; the published
  head is read before the repository lease is released; options `checkpointRoot`
  and `publishedHead`. `gitea-api.d.mts` declares `getBranch`.
- `install.sh` copies the module and test; `provision.sh check` runs the test.
- `packages/core/src/argus_core/tasks.py`: five reasons join `ENV_BLOCK_REASONS`;
  the dashboard inbox labels them; [failure classes](failure-classes.spec.md) 3.3
  lists them.

## Verification boundary

- Commands:
  - `integrations/nanoclaw/provision.sh check` runs `argus-checkpoint.test.ts` and `argus-accounts.test.ts` in a NanoClaw checkout.
  - `uv run pytest -q -p no:cacheprovider apps/api/tests/test_resumability_preflight.py apps/api/tests/test_task_finalization.py`
- Verified: fixture level. `argus-checkpoint.test.ts` uses real git with disposable fixtures and two group directories sharing only the store (see 3.8); the API tests use an in-memory database.
- Not verified: checkpoint and restore across real nodes with real harness CLIs, the real store at production size, and any production node.
