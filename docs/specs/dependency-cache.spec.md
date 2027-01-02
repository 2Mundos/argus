---
status: partial
created: 2026-12-14
updated: 2027-01-02
---

# Dependency download cache for native workers

# 1. Purpose and Scope

Every native worker attempt starts with a fresh task workspace, so `npm ci`,
`uv pip install` and friends download the same packages again for every task.
This spec adds an opt-in, supervisor-owned cache of **verified package
downloads** that the [native worker](native-worker.spec.md) hands to an attempt
as a private copy. It reuses downloads only. Installed trees (`.venv`,
`node_modules`), credentials, registry auth config and any writable cache stay
per attempt. For ecosystems a project declares, 3.6 additionally prepares a
locked store once per lockfile digest in an isolated prep container, so a
session whose package index is unreachable or untrusted can still install offline. A
session behind the credential proxy does have a TLS path to public indexes (an opaque
tunnel, see [native worker](native-worker.spec.md)); an undeclared ecosystem installs
cold through it.

It is separate from [task workspace](task-workspace.spec.md) retention and
[workspace cleanup](workspace-cleanup.spec.md): the store lives outside the
workspaces root and has its own quota and eviction.

# 2. Non-Goals

- No sharing of `.venv`, `node_modules`, `~/.npmrc`, `pip.conf`, tokens or any
  directory a task can write.
- No downloads by the supervisor process and no registry credentials anywhere
  in preparation. An undeclared miss is a normal cold install through the
  task's own proxy path; declared preparation (3.6) runs the ecosystem's tool
  in a credential-free prep container instead.
- No broader sandbox: the task container gets one extra private bind mount and
  nothing else (no store mount, no new capabilities).
- No package manager whose download format cannot be served from a plain file
  copy (see Open items).
- No caching of build outputs, compiled extensions or post-install artifacts.

# 3. Decisions Made

## 3.1 Content addressed, lockfile gated

The store keeps a blob only under the digest a lockfile pins:
`<store>/scopes/<scope>/blobs/<algo>/<hex>`. Accepted pins, read from the
workspace root only:

- `uv.lock`: wheel and sdist entries with `hash = "sha256:…"` and a URL (the
  URL's last segment is the file name the wheelhouse uses).
- `package-lock.json` / `npm-shrinkwrap.json` (v2/v3 `packages`): entries with
  a `resolved` URL and a `sha512-…` integrity. `sha1` and other weak digests,
  `link` entries and file names that are empty, `.`/`..` or contain a separator
  are ignored.

Because a blob is stored under its own digest, a task that rewrites its
lockfile can only ever add bytes that are served to lockfiles pinning exactly
those bytes. A lockfile that changes a version misses instead of getting the
old file. A lockfile is opened with `O_NOFOLLOW`, must be a regular file and at
most 32 MiB; a file that is unreadable or malformed, including nesting past the
parser's limit, contributes nothing, not even the entries before the error.

## 3.2 Trust scope

A scope is `(project, prompt_trust, platform)`, hashed into the directory name.
Blobs never cross a scope: another project, a `worker`-trust task or a host of
another OS or machine gets a cold miss. Wheels whose platform tags all name
another OS or machine are not served (`py3-none-any`, sdists and unknown tags
are; the installer still checks the full tags). npm tarballs are platform
neutral.

## 3.3 Attempt lifecycle

1. **Before the container starts** the supervisor clears the instance's
   scratch directory (`<store>/scratch/<instance>/`, a crash's leftover) and
   creates `<store>/scratch/<instance>/<container>/` with `wheelhouse/`,
   `npm/` and `pip/`. Each pinned blob the scope holds is **copied** (never
   linked) into it: wheels and sdists to `wheelhouse/<file name>`, npm
   tarballs to `npm/_cacache/content-v2/sha512/…` (npm reads content by
   integrity without index entries). Every copy is re-hashed; a blob whose
   bytes no longer match is deleted from the store and counted as an
   integrity failure and a miss.
2. The directory is bind-mounted read-write at the same path, and the
   container gets `ARGUS_DEP_WHEELHOUSE`, `PIP_FIND_LINKS`, `UV_FIND_LINKS`
   (the wheelhouse), `PIP_CACHE_DIR` (`pip/`) and `npm_config_cache` (`npm/`).
   The store's `scopes/` tree is never mounted.
3. **After the container stops** (before the checkpoint step), the supervisor
   walks the scratch directory without following symlinks and admits regular
   files whose sha256 or sha512 matches a digest pinned by the lockfile as read
   before or after the attempt and missing from the store. Each candidate is
   copied into `scopes/<scope>/tmp/`, hashed while copying, `fsync`ed, made
   read-only and renamed into place. Then the scratch directory is removed by the
   attempt cleanup of 3.7, quarantine included.

A cache error of any kind never fails the attempt: it logs and the install runs cold.
Counts of hits, misses, integrity failures and bytes are logged per attempt.

What fills the store: npm's own downloads into `npm_config_cache`, pip's
response bodies in `PIP_CACHE_DIR`, and files a task places in the wheelhouse
(for example `pip download -d "$ARGUS_DEP_WHEELHOUSE"`). What reads it: `npm ci`
/ `npm install` with a lockfile (transparent), and `pip install` /
`uv pip install` through the find-links variables.

## 3.4 Concurrency, quota and eviction

Admission and eviction hold an exclusive `flock` on the scope's `.lock`, and
the scope's `tmp/` is emptied under it before admitting. Renames are atomic and
the same digest means the same bytes, so concurrent writers leave one verified
blob. Readers take no lock: a blob evicted mid-read is either still read whole
through its open descriptor or missed.

Each scope has a byte quota (`ARGUS_DEP_CACHE_MAX_BYTES`, default 2 GiB). After
admitting, least recently served blobs (a hit refreshes the mtime) are removed
until the scope fits. One blob larger than 512 MiB, or than the whole quota, is
never admitted, and one harvest reads at most 20,000 files. Under [disk pressure](disk-pressure.spec.md),
`DepCache.reclaim` also removes least recently served blobs across scopes, under
the same scope lock, below the quota.

## 3.5 Settings

- `ARGUS_DEP_CACHE_DIR`: the store. Unset (the default) turns the download cache
  off; declared preparations (3.6) still run, in the private store of 3.9. It must
  not equal, contain or lie inside `ARGUS_WORKSPACES_ROOT` (task containers mount
  that root); `argus-worker` refuses to start otherwise.
- `ARGUS_DEP_CACHE_MAX_BYTES`: per-scope quota, positive. It bounds the preparations
  of 3.6 with the download cache on or off.

The session scratch (3.9) has its own settings. With the cache off the worker still
keeps a private store for it and for declared preparations.

## 3.7 Host store trust

The dependency cache is supervisor-owned host state. Task containers never see
the store; a hostile path on the host must not redirect reads or writes.

Before every store use (`prepare`, `harvest`, `reclaim`, host prep publish,
reuse, eviction and discard of instance scratch under the store), the worker
re-validates:

- **Workspace overlap.** Configured paths must not contain `..`. Overlap is
  judged on canonical directories: `realpath(ARGUS_WORKSPACES_ROOT)` when that
  path exists (symlinks in the workspaces path are followed for this check
  only; a missing workspaces root uses its absolute normalised path) against the
  store root, which must not itself be a symbolic link. Lexical tricks such as
  `../` in `ARGUS_DEP_CACHE_DIR` are rejected at worker start.
- **Store root.** An absolute path reached without following a symlink at the
  store itself: the store is a real directory owned only by the worker process
  user (`st_uid == getuid()`; the native worker is unsupported when run as root)
  and private (`0o077` clear). Each
  ancestor up to `/` is a real directory, not group- or world-writable (`0o022`),
  and owned by the worker user or the system (`uid` 0); foreign-owned ancestors
  are refused. A missing store root is created once as `0700` only after those
  ancestor checks on its parent (a missing ancestor is refused, not created);
  nothing chmods an existing path.
- **Existing top-level children.** When present, each of `scopes/`, `scratch/`,
  and `preps/` is a real private directory owned by the worker, not a symlink.
- **Existing scope directories.** When present, each `scopes/<scope>/` in use is
  likewise a real private directory, not a symlink. Reclaim checks each one before it
  lists it and again before it takes the lock; one that fails, or whose lock cannot be
  opened, is left and counts as one unknown entry, and the other scopes go on.
- **Paths under the store.** Every path passed in or derived for I/O uses safe
  single path components (no `.`, `..`, or separators). Scratch paths must be
  `scratch/<instance-id>/…` with validated instance and name segments. Prep
  publish paths are built only from validated scope keys, ecosystem ids and
  digests. Destructive operations remove entries only through `openat` from the
  verified store root, so a symlink cannot redirect deletion outside the store,
  whether it is the entry itself or a directory on the way to it. Harvest and
  reclaim list a scope's blobs through the same directory handles, and harvest
  admits through them: a `blobs/` or `blobs/<algo>/` that is a symlink fails that
  harvest, and reclaim skips it (a linked `blobs/` counts as one unknown entry) and
  goes on with the other scopes.

Blob reads walk the store with verified directory `openat` handles, open each
blob with `O_NOFOLLOW` and `O_NONBLOCK`, and `fstat` it as a regular file before
copying (3.1). Harvest walks already refuse symlinks and non-regular files (3.3).
Prep-container output trees are validated before publication. **Contained symlinks**
inside a prep store (`cache/` or `store/`) are allowed when the resolved target is a
file or directory under that store tree. Absolute link text emitted inside the prep
container under `/prep/out/cache` or `/prep/out/store` is resolved against the host
store root whenever the store is validated or copied; other absolute paths must lie
under the host store directory. The published store keeps the container's text (older uv
releases link each wheel to its archive this way), so such a link dangles for an
ordinary host tool. Links that escape, leave the tree or dangle once resolved are
refused, as are FIFOs, sockets and other special types. Private copies rewrite links to
store-relative text so the attempt directory is self-contained, and preserve each
entry's permission bits (`0o777` mask) without setuid, setgid, or sticky. Admission
only chmods temporaries the supervisor just created under a validated scope lock.

**Prep/session UID.** Prep containers run as the worker's own `uid:gid`
(`depprep.prep_identity`), so the private per-run directories stay `0700`, the output
is owned by the worker and can be validated, renamed and removed with no widened
permission. The mounted output directory is itself `0700` whatever the prep uid is: a
bind mount is entered without passing the private directories above it, so a container of
another uid is stopped by that mode alone. It then fails closed, with nothing published
and nothing left that the worker cannot remove (real-Docker test); a root worker
is not a supported way to run dependency preparation (it would fall back to the
unprivileged `1000:1000`, which cannot reach the per-run directories either). Session
containers use the project image user (typically uid 1000) with each
`PreparedEco.attempt_dir` bind-mounted host path-for-path (`loop._run_in_container`;
`UV_CACHE_DIR` points at `attempt_dir/cache` on the host). Published `preps/` stores
stay worker-private `0700`; only **attempt copies** under `scratch/<instance>/…`
apply `_session_mount_mode` (group and other read/write on regular files, group and
other `rwx` on directories inside the copied tree, masked to `0o777`) so a session
container whose uid differs from the worker but shares the host owner gid still
passes POSIX permission checks. `test_prep_attempt_cache_cross_uid_rw_on_copied_files`
runs `docker run --user 1001:<host gid>` with production-shaped `attempt_dir` bind
mounts.

**Attempt cleanup.** Nothing is run inside the task container, and no path the task
can change is handed to a recursive tool. After teardown and lease release the worker
asks docker whether the session container is stopped (`ContainerRunner.confirm_stopped`).
Every destructive container step (teardown `stop`, kill, `rm -f`, the quarantine
sweep) is anchored on the immutable container id that `docker create` returned when
the worker made it, never on a name, because names are reused. Before acting,
`inspect --type container <id>` must show that same id and this instance's
`argus.worker.instance` label (teardown also checks the name); only then is the
container signalled, waited on, killed or removed, by id. An id that no longer exists
means nothing of ours runs and nothing is touched, so a replacement that reuses the
name (foreign, or a newer attempt with the same label) is never reached. An attempt
that never launched, or whose start never returned an id, has only a name: that name
is looked at read-only and any container found under it is "not confirmed" and left
alone. A foreign or unlabelled container, a mismatching id, an unparseable answer or
an unreachable daemon is likewise "not confirmed". A quarantine group is stored under
the exact container id, so a sweep, even after a restart, proves that id stopped (or
gone) and nothing else. The `leftover` key, which stands for "no known id", is swept only
when docker positively reports nothing of this instance alive. Whether a failed quarantine, a later attempt or a restarted worker may touch
`scratch/` is decided by a fact about docker, not by process memory: recursive scratch
cleanup, the `leftover` quarantine and its sweep run only when `docker ps` (by this
instance's label; running, paused or restarting) positively reports nothing alive.
If a container is alive or docker does not answer, the next attempt installs cold
(or, for a required ecosystem, is held) and nothing under `scratch/` is changed; the
synthetic `leftover` key is never treated as proof that a container stopped. Only a confirmed stop allows
destructive steps; otherwise the attempt's directories are moved, untouched, to
`quarantine/<instance>/<container>/` (a rename by directory fd; the task's bind mount
follows the inode) and nothing is deleted, chmod-ed or harvested.

With a confirmed stop, `DepCache.discard_attempt` removes the tree with directory fds
and `O_NOFOLLOW` (a planted symlink is unlinked, never followed; worker-owned
directories left unreadable or read-only get their owner bits back through the fd just
opened). Every removal under the store is this one walk. It takes a tree of any depth
with a fixed number of descriptors and no recursion: it goes back up through `..`, and
stops if that is not the directory it came down from.
Entries another uid made unreadable or unwritable are reported as `(uid, gid)` owners.
For each owner the worker runs one throwaway container from the **operator's agent
image** (`ARGUS_AGENT_IMAGE`; never the project runtime image, which the project
controls) as exactly that `uid:gid`, with no network, no capabilities,
`no-new-privileges`, a read-only root and only that attempt directory mounted at
`/attempt`; its single command is `chmod -f -R a+rwX /attempt`. The helper is
`docker create`d first (the creation is always allowed to settle, so a cancelled
step cannot leave a CLI that creates it later) and then `docker start -a`ed under a
30 s timeout. A cancelled or timed-out docker CLI is killed and reaped by the runner.
In every outcome the worker removes, by id, only containers carrying that call's
unique `argus.scrub` label; helpers of other attempts and unrelated containers are
never selected. The helper is only ever started from an id the create returned.

**Actual mount source.** Docker bind-mounts `<ARGUS_WORKSPACES_ROOT>/<instance>`, not
the root, so the startup overlap check is not enough: its final component could be a
symlink to the private store, which the daemon follows. Before each launch with a
dependency cache the worker requires that source to be a real directory (a symlink,
even to a harmless place, is refused), opened without following links and identical to
what was inspected, whose canonical path does not overlap the store in either
direction. Every other bind source of the session (the proxy CA file, the attempt
directories) is checked too: it is an attempt directory of this store, or it lies
outside the store.

Docker resolves a bind source **by name, when the container starts**. `docker inspect`
on the created container only repeats the path it was given, so no inspection proves
what will be mounted, and the window between the check and the start stays open. The
worker narrows who can use it: it resolves each path one component at a time from `/`,
and at every step (the directories holding its symbolic links included) refuses a name
that looks replaceable:

- **By another user.** A directory on the way must be owned by the worker user or root
  and not be writable by others, with two exceptions: a sticky directory whose entry one
  of them owns, and a group-writable directory whose group is the worker's own primary
  group with no other listed member and no POSIX ACL (hosts with umask 002). A missing
  source needs a directory where nobody else can create it.
- **By a task.** A task can run with the worker's uid, so ownership and mode say nothing
  about it. No source other than the workspace itself may go through
  `ARGUS_WORKSPACES_ROOT` (every instance's workspace, not only this one) or another
  writable mount of the session, recognised by inode. `ARGUS_PROXY_CA_DIR` must
  therefore lie outside the workspaces root.

Anything else starts nothing and fails the task. These are checks on paths, not proof.
They **cannot** establish safety against:

- a mount alias (a bind mount elsewhere) of a directory further down a workspace, or a
  directory a task writes through a mount this worker does not know, such as another
  pool's workspaces root or a container it did not start;
- ACLs other than POSIX access ACLs;
- group members the host's user database does not enumerate, and processes that keep
  a group they no longer belong to;
- a host process with the worker's uid, or root.

Closing the window for those needs a source pinned by inode, which is not implemented
(see Open items). A `/proc/<pid>/fd/<n>` bind source is refused by the container runtime
(the descriptor belongs to another mount namespace). A `local` volume over that
descriptor works but hides the host path from
[workspace cleanup](workspace-cleanup.spec.md), whose `container_mount` check needs it.

The container is first only *created* (`docker create`): none of the image's code runs
yet. What the daemon recorded for that exact container id is then read in one `inspect`:
the id, this worker's instance label and the launch label must be the ones requested, and
the mounts must be exactly the validated ones, each a bind with the same canonical
source, target and access mode. Any other mount is a mismatch, including the anonymous
volume of an image that declares `VOLUME`, so such an image cannot run while the cache is
on. On a mismatch, or when the daemon does not answer, the container is removed by id and
never started. Only then is `docker start <id>` issued. If a
create, or a start whose outcome is unknown (timeout, cancellation, error), leaves a
container that might still start, it is removed by id and confirmed absent before the
launch record is dropped and the attempt cleaned; otherwise the record stays and the
recovery pass (which also accepts only a confirmed removal) owns it.

**Prep containers.** A prep run is `docker create` + `docker start -a` (never
`docker run --rm`), with the instance label and a unique launch label, after a durable
launch record. A create that answers exit 0 must yield a proved container id before
`start`; an unproved id is a `PrepError` and never started. The same `inspect` check as
for a session (id, labels, exactly the two intended mounts) must also pass before
`start`; otherwise it is a `PrepError` and the image's code never runs. Whatever happens (exit,
timeout, cancellation, error) the container is removed by its exact id and confirmed
gone before the next step of the same publish attempt (offline probe, store validation,
rename into the published key) or before the per-run directory it mounts is deleted;
only then is the record dropped. A create the daemon did not answer, with
nothing found by label, or a removal that cannot be confirmed leaves the directory
exactly as it is and the record standing, so later preps and scratch cleanup stay
blocked, also after a restart, until the worker's recovery pass finds the container by
its launch and instance labels, proves ownership on its full immutable id, and removes
only that id; zero, ambiguous, malformed or foreign matches fail closed with no
destructive step. The abandoned directory then stays for an operator. A daemon's own
error response settles the create.

**Cancellation during `launch_begin`.** The durable record is written in a worker
thread (`asyncio.to_thread`). An in-process cancellation joins that thread before
deciding (the asyncio future may already be cancelled while the callable still runs, or
cancelled before the callable is scheduled at all). The join is bounded: the first
cancellation starts a 10 s deadline (`launch_write.JOIN_TIMEOUT_S`), which a later one
neither shortens nor extends; an attempt nobody cancels waits for its write. Cleanup runs
only after the write's `finally` has run (`settled`); if the join times out without
settlement the durable fence stays and the cancellation propagates, while the write, which
no cancellation can stop, goes on. If `docker create` was not yet issued and docker
**confirms** nothing carries the token (a successful `ps` listing with zero matches),
the record is dropped; a lookup error, timeout, nonzero listing, ambiguous ids or a
failed inspect keeps the fence. The per-run directory is preserved and the worker may
become idle again in the same process or after a restart only when the record was
dropped on a confirmed absence. If the thread finishes after the cancellation, or after
the join gave up, that late completion is settled the same way — no orphaned token without
recovery. A process that exits before that leaves the record as a crash would (below). Cancellation
always propagates to the caller; it is never treated like a failed registration
(`protect=False` still raises). A **process crash** after the record is durable but
before `docker create` is issued is indistinguishable from a lost create response that
may still land: the record stays, scratch stays blocked, and the recovery pass must find
a container by label before dropping anything; absence does not prove no container will
appear. Operator intervention may be required when recovery cannot resolve such a record.

**Durable ancestors.** A fence or a launch record is only relied on once every
directory above it is durable: each component of `quarantine/<instance>/<key>` and
`launches/<instance>` is fsynced (itself, then its parent, top-down) whether it was
created now or earlier, and so is the record's own entry. A mkdir or fsync error
removes what this call created and fails the step, so no helper and no session
container is started on a path a crash could lose.

**Unresolved session launch.** `docker create` returns the container's id only when it
finishes; a client that is cancelled, killed or loses its connection leaves the daemon
free to create the container later, holding the attempt's directories as its mounts,
while the name still looks absent. So before `docker create` the worker durably records the launch (an fsynced directory
`launches/<instance>/<token>`, the token also set as the container label
`argus.worker.launch`); if that cannot be written, no container is started. The
record is dropped once an id comes back, or the daemon answers with its own error
response (`Error response from daemon`, after which nothing can appear). In any other
outcome the record stays, the attempt's directories are quarantined untouched, and
every scratch cleanup and quarantine sweep of `leftover` is blocked, in this worker
and after a restart. The record is resolved only by finding the container by its
launch label, proving it ours and stopping it by id; the absence of the container or
of its name is never proof, so a launch that never lands blocks scratch cleanup until
an operator removes the record after checking the daemon. Nothing is ever acted on by
name. With no attempt directory mounted (or no cache) no record is needed.

Recovery of a launch is bounded end to end: each docker call of the stop has its own
deadline, the stop as a whole and the whole recovery have another, and an overrun
cancels the call, which kills and reaps its docker client, so none stays behind. An
overrun is not a failure to proceed: the worker confirms by id (inspect) whether the
container is stopped; only that proof lets the record go and the attempt be cleaned.
Otherwise the record stays, the mounted directories stay untouched and scratch stays
blocked, in this worker and after a restart, while the task and its leases move on.

**Unsettled creation.** A creation is settled only by a positive answer: the daemon made
the container (exit 0 with an id; it is then found by its token label and removed by
id) or rejected the request with its own `Error response from daemon`. A nonzero exit
without that response, a client that raised or was killed, or a future that finished
with an exception answers nothing, and is treated like a timeout. Reaping the docker client proves nothing about the daemon: a
`create` that stayed unanswered (and no container of its token seen) may still land later, and the absence of the container is not proof that
it never will. So the fence is written before any helper exists, as the entry's own
name: one fsynced rename moves the attempt into quarantine (or renames the quarantined
entry in place) to `<entry>.f-<token>`. There is no marker file and no in-memory
fallback, so there is no window between "fenced" and "moved". If the rename or its
fsync fails, it is undone, no helper is created and the attempt stays untouched in
`scratch/` for the normal idle-gated cleanup. Nothing inside a fenced entry is read,
changed or deleted, in this worker or after a restart. Only observing the late
container (found by its token label, removed by id, never started) releases the
fence, by renaming the suffix back, and only once the creation is settled and a
removal pass has confirmed no container of the token remains; a removal that times
out, errors or is cancelled keeps the fence; a sweep that merely finds nothing leaves it in
place, a malformed fence name never releases, and a failed release stays fenced.
Fenced entries therefore stay until the late container appears or an operator renames
the entry; the daemon offers no acknowledgement or idempotency key that would prove an
abandoned create can no longer land, so this document does not claim one. A late container is
inert (created, never started). The host then
removes the tree again, for at most three rounds. Debris that survives, or any
cleanup error, moves the attempt to quarantine instead of leaving it in `scratch/`,
so it cannot block later scratch cleanup; a scratch leftover the host cannot delete
(a crash's debris) is parked the same way. After each attempt the worker retries at
most one quarantined container group, only once docker confirms that container is
gone. It starts after the group it looked at last, and an entry that cannot be removed
does not stop the others, so debris that stays never keeps the rest waiting. Cleanup
never raises into the attempt: teardown, lease release and the dependency harvest are
not skipped, and a stop that cannot be confirmed also skips the harvest. Quarantine is not yet counted by
[disk pressure](disk-pressure.spec.md).
Contained symlinks are resolved with a depth cap and cycle detection, including
directory-alias chains (`alias` → `real`, then `../alias/nested/f`).

**Limits.** Checks are point-in-time `lstat` walks and `O_NOFOLLOW` opens, not
directory file descriptors held for the whole attempt. A privileged attacker who
can swap a path between the check and an open could still redirect I/O; closing
that gap would need held `dir_fd` operations like
[task inputs](task-workspace.spec.md) 3.4. An operator with a briefly broken
layout gets a logged cache miss for that attempt, not a failed task.

## 3.6 Host-prepared ecosystems (declared lockfiles)

A project may declare up to one entry per approved ecosystem (`uv`, `pnpm`) in
its runtime spec ([project runtime](project-runtime.spec.md) 3): `id`,
workspace-relative `lockfile` ending in the ecosystem's lockfile name (printable,
without backticks: the task prompt quotes it),
`required`, and for `uv` optional `tools` (below). The declaration is admin state in `project_runtimes`, validated
like components; it never changes the project image or its recipe digest.
`Selection` carries it to the worker.

The declaration is the opt-in: it needs the worker's private store (the dependency
cache's, or the default scratch store of 3.9), not the download cache, so a worker
set up by the [launcher](launcher.spec.md) prepares it with no further setting.
After the checkout preflight and before the session container starts, the
supervisor prepares each declared ecosystem once per key: a sha256 over the lockfile and every
manifest of that ecosystem in the workspace (all `pyproject.toml` for uv; all
`package.json` and `pnpm-workspace.yaml` for pnpm), the declared tools, the platform, the
selected image id, and the adapter's prep schema — inside the trust scope of 3.2, under
`preps/<scope>/<ecosystem>/<digest>/`. A manifest that is a symbolic link counts by its
link text and by the content of the file it leads to in the workspace; nothing outside
the workspace is read. The link text of every linked directory counts too, since a
manifest may be reached through it.

A preparation is cancelled when the worker is stopped, which removes its
container and launch record. A worker killed outright (3.8) leaves the record.

Preparation never runs in the supervisor process. It runs
`uv sync --frozen --all-packages` (uv) or `pnpm fetch` (pnpm) in a one-shot
container from the selected project image: read-only root, all capabilities
dropped, `no-new-privileges`, the session container's CPU, memory and PID limits,
the worker's uid, tmpfs `/tmp`, a copy of the workspace
mounted read-only (generated trees and `.env*`/`.npmrc` excluded), the output
scratch as the only writable mount, and no credential env. `.env*` is every name that
starts with `.env`, so `.env-prod` and also `.envrc`: direnv files commonly export
credentials, and no approved ecosystem reads them. The tools write next to what they
install: pnpm `node_modules` beside the lockfile and every manifest, and a build backend
such as setuptools `*.egg-info` inside an editable uv workspace member. So every run,
of both ecosystems, first copies the input to a work directory under the output scratch
and runs there; it is never published. The links to that directory which pnpm registers
in the store (`projects/`) are dropped before the store is validated. The uv probe uses
a copy at another path than the seed's: uv keys what it built from a local tree by path,
so the probe, like a fresh task workspace, builds those again from the store alone. A
second run with
`--network none` must reproduce the install offline from the produced store
(`uv sync --frozen --offline --all-packages`; `pnpm install
--frozen-lockfile --offline --ignore-scripts`) before anything is published.
Publish is atomic under the scope flock (stage, `meta.json`, rename); an
incomplete directory is reprepared. The preparations of a scope, of all
ecosystems together, have their own budget of `ARGUS_DEP_CACHE_MAX_BYTES`,
separate from the blobs of 3.4. On publish, least recently published
preparations are evicted until they fit. The newest of each ecosystem always
stays, even over the budget, so two ecosystems cannot evict each other on every
attempt. A preparation that could not be removed still counts against the budget.

**Pinned `uvx` tools.** A repository may run a tool its lockfile does not have
(`uvx ruff@0.15.11 check`, for example from a pre-push hook). The `uv` entry lists up
to 8 of them in `tools`, each one exact `package@version` of a package whose command
has the package's name and answers `--version`; ranges, `latest`, extras, paths and URLs
are refused, and so are tools on `pnpm`. They share the uv entry because a session has one
`UV_CACHE_DIR`, so a project that uses them declares a `uv.lock`. The seed run executes
`uvx <tool> --version` for each after the sync, and the offline probe
`uvx --offline <tool> --version`. Each run leaves a tool environment in the cache that
links to the image's interpreter, outside the store; it is removed after the run, so the
store holds the downloads and a session builds the environment from them. A tool that
cannot be fetched or run fails the whole uv preparation, as any other failed step does.
A session runs a declared pin offline; a pin that was not declared is not in its copy and
fails.

Read-only directories in the workspace or in the produced store fail nothing: copies and
the published store get their modes after their content, and removal restores the owner
bits. A workspace or store nested too deep to copy, or any other error, is a failed
preparation (below), never a failed worker; output that is not UTF-8 is decoded with
replacement characters.

Each attempt receives a private copy (never a hardlink) of the published store,
mounted read-write at the same path, plus the adapter env: uv
`UV_CACHE_DIR=<copy>/cache`, `UV_OFFLINE=1`, `UV_FROZEN=true` (a read-only uv
cache refuses to initialise, because uv writes locks in it); pnpm
`npm_config_store_dir=<copy>/store`, `npm_config_offline=true`. The published
store is never mounted.

No declared ecosystem is dropped silently. One that is not prepared (a failed
preparation, no private store because `ARGUS_WORKER_SCRATCH_DIR=off`, an earlier
container that may still be alive) holds the task when it is required
(`runtime_failed`, via the runtime hold) before the container starts. When it is
optional the install runs cold, and before the session starts the worker posts a
progress note on the task naming the ecosystem, lockfile and reason. The task
prompt says for each declared lockfile how to install from the prepared copy
(`uv sync --frozen`; `pnpm install --frozen-lockfile`, which a pre-push hook that
runs Node tools needs first), which `uvx` tools were prepared, or that it could not
be prepared. The reason stays out
of the prompt's trusted lines because it can quote the output of project code.
Changing the ecosystems declaration wakes held tasks, like a recipe change does.

Disk cost, for a store of size S: S once per retained lockfile digest in the scope,
plus for each running attempt a full private copy (S) and the installed tree in its
workspace (about S; the two are on different mounts, so nothing is hardlinked).
Neither the copy nor the installed tree counts against
`ARGUS_WORKER_SCRATCH_SIZE`. This repository's own lockfiles make S about 240 MB
(uv) and 330 MB (pnpm). A GPU build of `torch` with its CUDA dependencies makes S
several GB, above the 2 GiB default quota: the newest preparation of each ecosystem
is still kept, but an older lockfile digest is evicted and downloaded again if it
returns.

Prep reads the checked-out workspace at prep time (on the first attempt that
is the base commit). Private indexes are not served: no credentials enter the
prep container, so a lockfile pinning private artifacts fails prep instead of
receiving secrets.

## 3.9 Session scratch

The container's `/tmp` is a tmpfs: memory-backed, counted against the container's
memory limit and small. `HOME` lives there, because engine files in it carry the
attempt's proxy token and must not reach the host's disk. Temporary files and package
caches do not belong there: a test run and a uv cache filled it together, and the agent
could no longer even open its pull request.

Each attempt therefore gets one disk-backed directory,
`<store>/scratch/<instance>/<container>-tmp/`, mounted read-write at
`/tmp/argus-scratch`. It holds `TMPDIR`, `XDG_CACHE_HOME`, `UV_CACHE_DIR`,
`npm_config_cache` and `npm_config_store_dir` (`wiring.SCRATCH_ENV`). The last one is
pnpm's store, which is otherwise in `HOME`. The Cursor CLI runs with
`--disable-auto-update`: it otherwise unpacks its newest release, over 500 MB, into `HOME`,
and the run ends with a full disk. A prepared or private cache of this spec wins
over the default of the same variable, in the container's environment and in every
engine's `docker exec`.

- **Isolation.** One attempt, one directory, outside the workspace. It is `0777` for a
  session of any uid, and only its owner reaches it on the host because the directories
  above it stay `0700`. The target is below `/tmp`, so an engine sandbox that allows
  `/tmp` (Codex `workspace-write`) needs no other rule. Unlike `/tmp` it is not
  `noexec`; neither is the workspace.
- **Lifecycle.** It follows every rule of 3.7: mount validation, the launch record, and
  removal only once docker confirms by id that the container stopped, quarantine
  otherwise. It is never reused.
- **Bound.** A bind mount has no size of its own, and a kernel quota needs root. The
  worker measures the allocated bytes every 30 s; an attempt over
  `ARGUS_WORKER_SCRATCH_SIZE` is blocked as `worker_env`
  ([failure classes](failure-classes.spec.md) 3.4). Writes may pass the limit until the
  next measurement, and directories nested more than 256 deep are not measured. It
  stops a runaway, not a hostile task, which can fill the workspace's disk just as well.
- **Fallback.** When the store is untrusted or an earlier container may still be alive,
  the attempt runs with everything in `/tmp`, as before, and the worker logs why.

Settings:

- `ARGUS_WORKER_SCRATCH_DIR`: the store when the cache is off; default
  `~/.argus-worker-scratch` (the trust rules of 3.7 refuse a path below a group-writable
  `~/.local`). `off` keeps everything in `/tmp` and prepares no declared ecosystem
  (3.6). With the cache on the scratch lives in `ARGUS_DEP_CACHE_DIR`, and naming another directory is refused at start.
- `ARGUS_WORKER_SCRATCH_SIZE`: the limit of one attempt, default `10g`.
- `ARGUS_WORKER_TMPFS_SIZE`: the size of `/tmp`, default `512m`. What it holds counts
  against `ARGUS_WORKER_MEMORY`.

Because the store now exists by default, so do its launch rules: an image that declares
`VOLUME`, or a workspace path another user could retarget, is refused (3.7) unless the
scratch is `off` and the cache is not configured.

## 3.8 Known limitations

- **Mount source race.** The check between `create` and `start` (3.7) does not close the
  window between the host check and the daemon's own resolution of each source. It stops
  the image's code from running on mounts that differ from the validated ones when they
  are inspected, but Docker resolves the source names again at `start`. A name replaced
  between the inspect and the start is still followed. The path checks of 3.7 limit who
  can do that and list the cases they miss.
- **One worker per instance id.** The launch, fence and scratch rules assume that a
  single worker process uses an instance id (`ARGUS_WORKER_INSTANCE`, by default the
  worker name) with a given Docker daemon and store. Nothing enforces it: there is no
  cross-process lock. A second process with the same id removes the first one's
  containers when it starts (the orphan sweep selects by instance label), treats its
  launch records as abandoned and may clean its scratch. Workers with different ids may
  share a store.
- **A launch that is never observed blocks cleanup.** A launch record whose container the
  recovery pass never finds is not dropped, because absence is not proof. While it stands,
  scratch cleanup and the `leftover` sweep of that instance do not run, undeclared
  installs are cold and a required ecosystem holds its task. The startup orphan sweep
  runs before recovery and removes containers without resolving their records, so a worker
  that died between the record and its removal (a session being launched, or a prep run)
  normally leaves such a record. To clear it, the operator:
  1. stops the worker of that instance and lists `<store>/launches/<instance>/`; each
     entry is one token;
  2. runs `docker ps -a --no-trunc --filter label=argus.worker.launch=<token>` and removes
     any container found, by its full id;
  3. makes sure no create request is still in flight in the daemon. Only a daemon restart
     after the record was made proves it, and it may stop unrelated containers;
  4. repeats step 2, then removes the empty directory with
     `rmdir <store>/launches/<instance>/<token>` and starts the worker, which then cleans
     the scratch and the quarantine itself. A directory kept by an unsettled prep run,
     `<store>/preps/<scope>/<ecosystem>/tmp/<digest>-<id>/`, is not cleaned automatically
     and can be deleted at this point.
- **Crash between the record and the request.** A worker that dies after the launch record
  is durable and before `docker create` is sent leaves the same state as a lost response.
  Nothing tells the two apart, so the record stays and needs the same manual steps.
- **Not tested.** A worker whose uid is not 1000, rootless Docker, a daemon with
  `userns-remap`, and a pnpm preparation in a real container (the tests run the adapter's
  scripts on the host with a stand-in `pnpm`).

# 4. Open Questions

- Should a scope also include the repository, for projects that span
  repositories with different trust?

## Open items

- Session bind sources are checked by path, not pinned by inode, so the window between
  the check and the container start stays open to the cases listed in 3.7. Pinning them
  needs workspace cleanup to recognise a mount that does not show its host path.
- Prepared stores are not yet in disk-pressure reclaim or storage-usage
  reporting; only the per-scope quota evicts them. The directory a killed
  preparation leaves under `preps/<scope>/<ecosystem>/tmp/` is not swept.
- The prep key does not cover build backend sources (`setup.py`, in-tree
  backends). A branch that changes only those runs them while seeding, and if it
  publishes a key first, other tasks of the same project and trust level reuse
  that store.
- Prep reads the checked-out workspace as-is; manifests a later attempt
  inherited from an earlier one re-prepare under their own digest instead of
  being pinned to the base commit.
- `uv` seeding covers what `uv sync --frozen --all-packages` resolves; a
  session install that needs more (extras, a changed lockfile) still misses
  offline and fails closed.
- Undeclared lockfiles: only workspace-root lockfiles are read for the
  download cache (3.1); nested ones are cold unless declared per 3.6.
- No metrics, API or dashboard surface; the per-attempt counts are only logged.
  [Storage usage](storage-usage.spec.md) does not measure the store yet.
- Launcher settings (`argus worker setup`) do not persist `ARGUS_DEP_CACHE_DIR` or
  `ARGUS_DEP_CACHE_MAX_BYTES`, so a launcher install has no download cache and the
  default quota.
- A failed optional preparation is reported on the task, not in the project's
  runtime view, and is tried again by every attempt.

# 5. Constraints

- Single node, local filesystem, no external service. The download cache is off by
  default; preparation is opted into by a project's runtime declaration.
- No credential, auth file or network path added; the task container profile
  is unchanged apart from the private mount.
- English only.

# 6. Implementation Consequences

- **Worker:** `apps/worker/src/argus_worker/workspace/depcache.py` (scope,
  lockfile parsing, prepare, harvest, quota) and `depprep.py` (3.6 adapters,
  prep container, publish, eviction), wired in `attempt_dirs.py` (`AttemptDirs`: the
  attempt's directories, launch records, quarantine and re-own fence), which `loop.py`
  calls before the container and after it, and configured in `cli.py`. The declaration lives in `argus_core.runtime` (`EcosystemRef`,
  `Selection.ecosystems`); the API carries it in the selection and wakes held
  tasks when it changes.
- **Tests:** `apps/worker/tests/test_depcache.py` (two isolated fixture
  installs per manager with real `uv pip` and `npm ci` offline, scope, platform
  and lockfile boundaries, integrity, symlinks, concurrent writers, offline
  miss, quota and eviction), `test_depprep.py` (keying, reuse, scope, failure
  kinds, quota, prep-container isolation, a default worker's preparation serving a
  real `uv sync --frozen --offline` with its index gone, a pinned `uvx` tool served to a
  git pre-push hook the same way, and an opt-in real-Docker prep), and
  wiring tests in `test_loop.py`.

## Verification boundary

- Commands: `uv run pytest -q -p no:cacheprovider apps/worker/tests/test_depcache.py apps/worker/tests/test_depprep.py apps/worker/tests/test_loop.py`;
  `make test-docker-prep` for the real prep containers (CI's `docker-integration`
  job runs it when the prep code, its tests or the workflow change).
- Verified: fixture wheels and npm tarballs from a local origin directory, real
  `uv pip install --offline --no-index` and `npm ci --offline` against the
  private copies, a stub Docker for the mount and environment, and one real
  Docker prep (seed plus `--network none` probe, then an offline session sync
  from the attempt's cache copy in the same image), also with an editable
  setuptools workspace member synced into a fresh workspace. Host trust checks cover safe
  and unsafe directory ownership, modes, symlinks at the store root, scope and
  blob edges, workspace overlap at use time, reuse across `prepare`/`harvest`, and
  which bind sources are refused as replaceable by another user or by a task with the
  worker's uid; not a live swap between validation and open, nor mount aliases.
- Not verified: a real registry beyond the public index, a pnpm prep inside a
  project image, a real task container, or a fleet node.
