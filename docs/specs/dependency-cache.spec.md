---
status: partial
created: 2026-12-14
updated: 2026-12-14
---

# Dependency download cache for native workers

# 1. Purpose and Scope

Every native worker attempt starts with a fresh task workspace, so `npm ci`,
`uv pip install` and friends download the same packages again for every task.
This spec adds an opt-in, supervisor-owned cache of **verified package
downloads** that the [native worker](native-worker.spec.md) hands to an attempt
as a private copy. It reuses downloads only. Installed trees (`.venv`,
`node_modules`), credentials, registry auth config and any writable cache stay
per attempt.

It is separate from [task workspace](task-workspace.spec.md) retention and
[workspace cleanup](workspace-cleanup.spec.md): the store lives outside the
workspaces root and has its own quota and eviction.

# 2. Non-Goals

- No sharing of `.venv`, `node_modules`, `~/.npmrc`, `pip.conf`, tokens or any
  directory a task can write.
- No new network access. The supervisor never downloads a package; a miss is a
  normal cold install through the task's own proxy path.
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
most 32 MiB; anything unreadable or malformed contributes nothing.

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
   read-only and renamed into place. Then the scratch directory is deleted.

A cache error never fails the attempt: it logs and the install runs cold.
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
until the scope fits. One blob larger than 512 MiB is never admitted, and one
harvest reads at most 20,000 files. Under [disk pressure](disk-pressure.spec.md),
`DepCache.reclaim` also removes least recently served blobs across scopes, under
the same scope lock, below the quota.

## 3.5 Settings

- `ARGUS_DEP_CACHE_DIR`: the store. Unset (the default) turns the cache off and
  changes nothing. It must not equal, contain or lie inside
  `ARGUS_WORKSPACES_ROOT` (task containers mount that root); `argus-worker`
  refuses to start otherwise.
- `ARGUS_DEP_CACHE_MAX_BYTES`: per-scope quota, positive.

# 4. Open Questions

- Should a scope also include the repository, for projects that span
  repositories with different trust?

## Open items

- `uv sync` / `uv.lock` installs ignore find-links and uv keeps no wheel bytes
  in its cache, so they neither read nor fill the store; serving them needs a
  local index or uv cache seeding.
- pnpm (`pnpm-lock.yaml`) is not supported: its store is per-file, not per
  tarball.
- Only root lockfiles are read; nested workspaces are cold.
- No metrics, API or dashboard surface; the per-attempt counts are only logged.
  [Storage usage](storage-usage.spec.md) does not measure the store yet.
- Launcher settings (`argus worker setup --native`) do not set the variables.

# 5. Constraints

- Single node, local filesystem, no external service, off by default.
- No credential, auth file or network path added; the task container profile
  is unchanged apart from the private mount.
- English only.

# 6. Implementation Consequences

- **Worker:** `apps/worker/src/argus_worker/workspace/depcache.py` (scope,
  lockfile parsing, prepare, harvest, quota), wired in `loop.py`
  (`_run_container` prepares before the container and harvests after it) and
  configured in `cli.py`.
- **Tests:** `apps/worker/tests/test_depcache.py` (two isolated fixture
  installs per manager with real `uv pip` and `npm ci` offline, scope, platform
  and lockfile boundaries, integrity, symlinks, concurrent writers, offline
  miss, quota and eviction) and one wiring test in `test_loop.py`.

## Verification boundary

- Commands: `uv run pytest -q -p no:cacheprovider apps/worker/tests/test_depcache.py apps/worker/tests/test_loop.py`.
- Verified: fixture wheels and npm tarballs from a local origin directory, real
  `uv pip install --offline --no-index` and `npm ci --offline` against the
  private copies, a stub Docker for the mount and environment.
- Not verified: a real registry, a real task container, or a fleet node.
