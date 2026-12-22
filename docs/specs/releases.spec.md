---
status: implemented
created: 2026-10-18
updated: 2026-12-22
---

# Releases

# 1. Purpose and Scope

A release is a SemVer tag `vX.Y.Z` on `main`, a notes document committed with
it, and one container image (`linux/amd64` and `linux/arm64`) built from that
tag. A notes pull request and one tag cut it; pushing the tag builds and
publishes everything else.

- `make release` (`scripts/release.py`) infers the next version from the
  history since the last tag, writes `docs/releases/YYYY-MM-DD.vX-Y-Z.ref.md`,
  commits it on `release/vX.Y.Z`, pushes that branch and opens a pull request
  (`gh` when installed, otherwise it prints the command). It does not touch
  `main` and creates no tag. `ARGS=--dry-run` only prints; `ARGS=--version`
  chooses the version.
- After the notes PR is squash-merged, `make release ARGS=--tag` tags the commit
  that added the notes on `main` and pushes only that tag. The release workflow
  builds from the tag.
- `make release-auto` runs both phases in one command: it prepares the notes PR,
  waits for the PR's checks, squash-merges it, pulls `main` and tags (3.10). It
  needs `gh`; the manual two-step flow stays as the fallback.
- `.github/workflows/release.yaml` runs on a `v*` tag push (or by hand for an
  existing tag). It builds `deploy/Dockerfile.api` with the version baked in,
  pushes `ghcr.io/<owner>/argus:vX.Y.Z` to the GitHub container registry, and,
  once the worker images are verified (3.9), moves `latest` (3.7) and
  creates the GitHub release with the notes as its body and `deploy/install.sh`
  as its one asset ([launcher](launcher.spec.md) 3.1); for a release that
  already exists it leaves the notes alone and re-attaches that asset.
- Quality CI ignores pushes and PRs whose diff is only under `docs/releases/`
  (3.8): the notes commit that accompanies the tag does not re-run the suite.
  On every other change, Quality still builds (without publishing) the
  `echo-worker` companion image (`examples/echo-worker/`) and the standalone
  `argus-worker-agent` image (`deploy/worker-agent/`) when their inputs change
  so those Dockerfiles cannot rot; `echo-worker` is never published.
- Further jobs build and push the standalone native agent image
  `ghcr.io/<owner>/argus-worker-agent:vX.Y.Z` ([native worker](native-worker.spec.md)
  3.2, [local workers](local-workers.spec.md) 3.1; built by
  `deploy/worker-agent/build.sh` with the version, revision and source labels),
  with the same `latest` rule. It is multi-arch: each architecture builds
  natively on its own runner (the ~6 GB agent image is impractical under QEMU)
  and pushes `vX.Y.Z-amd64` / `vX.Y.Z-arm64`; a manifest job joins them into
  the `vX.Y.Z` manifest and verifies both images (3.9). The per-architecture
  tags remain in the registry. (The retired `argus-nanoclaw-host` and
  `argus-nanoclaw-agent` images are no longer built or published.)
- A `worker-wheelhouse` job per architecture (amd64 and arm64, native runners) builds
  `argus-worker-wheelhouse-vX.Y.Z-<arch>.tar.gz` and its `.sha256` with
  `scripts/build_worker_wheelhouse.py` ([native worker](native-worker.spec.md) 3.1):
  the `argus-worker` and `argus-core` wheels at the release version plus the locked
  third-party wheels, proven by an offline install in a throwaway venv. `finalize`
  attaches both pairs to the GitHub release.
- The image carries the host launcher (`/app/bin/argus`) and every release's
  notes (`/app/releases/`), so `argus update` installs the matching launcher
  and shows the Upgrading sections it skips over ([launcher](launcher.spec.md)).
- The running process reports that version: `argus_build_info{version}`,
  `GET /api/system`, and the Home System widgets ([operations](operations.spec.md)).

# 2. Non-Goals

- No deploy step. Argus is single-node and self-hosted: the operator pulls the
  image and restarts. The notes say whether that is reversible.
- No floating `vX.Y` image tags. `vX.Y.Z` names one build; `latest` is the only
  moving tag (3.7).
- No version numbers in `pyproject.toml` or `package.json`. The tag is the only
  source of the version; nothing in the tree is bumped.
- No release branches or backports. A fix ships as the next patch from `main`.

# 3. Decisions Made

## 3.1 Version inference

The release range is `<previous tag>..HEAD` (the whole history for the first
release). Every commit is scanned for a breaking marker (`type!:` or a
`BREAKING CHANGE:` footer); the first-parent history decides the rest:

| Range contains | `0.y.z` | `≥ 1.0.0` |
| --- | --- | --- |
| a breaking marker | minor | major |
| a `feat` change | minor | minor |
| anything else | patch | patch |

Before 1.0 a breaking change bumps the minor version, as SemVer allows; 1.0.0 is
cut deliberately with `--version v1.0.0`. `--version` always overrides inference.

## 3.2 Notes are built from the first-parent history

Work lands on `main` as PR merge commits. A merge commit carries the PR title in
its subject (Gitea) or as the first body line (GitHub). The notes list
first-parent entries only: a PR appears once, under its title, with `(#N)`; the
commits inside it (formatting fixes, review rounds) do not. Other merge commits
(`Merge main into …`) are skipped. Entries are grouped by
Conventional Commit type into Features (`feat`), Fixes (`fix`) and Maintenance
(everything else), with the scope kept as a prefix (`accounts: …`).

## 3.3 Notes say whether an upgrade can be rolled back

The migration runner refuses a database newer than the build
([single-node](single-node.spec.md)), so an upgrade that adds a migration cannot
be undone by running the previous image. Every release's notes open with an
**Upgrading** section that lists the migrations added since the previous tag
and, when there are any, tells the operator to back up the database (or confirm
the Litestream replica is current) first and that rolling back means restoring
that backup. With no migrations it says rolling back is safe. Specs added or
changed in the range are linked there too, so behaviour changes are found
without reading the diff. Those links are absolute and pinned to the tag
(`https://github.com/2Mundos/argus/blob/vX.Y.Z/docs/specs/<name>`): the same
text is the GitHub release body, where a relative link resolves against the
release page and 404s, and a tag-pinned link shows the spec as it shipped.

## 3.4 Guards

The script refuses, before changing anything, when: the branch is not `main`;
the worktree is dirty (except `--dry-run`); `HEAD` differs from `origin/main`
after a fetch (a release is cut from what is published, nothing more and nothing
stale); a merged release newer than the newest published tag has notes that are
still untagged (notes for an older version are history and never block); the
range is empty; the tag is already published; or the `release/vX.Y.Z` branch
already exists.

`--tag` refuses when no merged notes are untagged, when several are (pass
`--version`), or when the tag is already published. The workflow refuses a tag
that is not `vX.Y.Z`, whose commit is not on `origin/main`, or that has no notes
file.

## 3.5 The version reaches the binary through the image

`deploy/Dockerfile.api` takes `ARG ARGUS_VERSION` and sets it as an environment
variable in the final image; `argus_api.ops.VERSION` reads it. Builds without the
argument (local, CI) report `0.0.0+dev`. The image also carries the OCI
`version`, `revision` and `source` labels.

## 3.6 Notes are indexed as a series

`docs/README.md` links `releases/` once instead of every file. The docs check
requires files there to be named `YYYY-MM-DD.vX-Y-Z.ref.md`.

## 3.7 `latest` follows the newest release

The `finalize` job (3.9) tags both the API image (`argus`) and the worker agent
image (`argus-worker-agent`) `latest` when the tag it builds is the highest
`vX.Y.Z` in the repository, so a dispatch rebuild of an older tag never moves
`latest` backwards. `latest` is for trying Argus; a deployment pins `vX.Y.Z`,
because pulling `latest` can apply migrations that make the upgrade one-way (3.3)
without the operator reading the notes first. The README names no version: its
`docker run` uses `latest` and says to replace it with a `vX.Y.Z` tag to pin.

## 3.8 Notes-only changes skip Quality

`make release` commits only the new notes file to `release/vX.Y.Z` and opens the
PR; after the squash merge, `make release ARGS=--tag` pushes only the tag.
Quality's `on.push` / `on.pull_request` use `paths-ignore:
docs/releases/**`, so neither the notes PR nor the merge commit starts Quality;
only the Release workflow runs for the tag. A commit or PR that touches anything
outside `docs/releases/` still runs Quality as usual. CodeQL default setup is
configured in the repository's Advanced Security settings (not in this tree) and
still runs on the notes push unless that setup is given a path filter or moved
to an advanced workflow with the same ignore.

## 3.9 A release is public only when it is ready

A release is **ready** when `ghcr.io/<owner>/argus:vX.Y.Z` and
`ghcr.io/<owner>/argus-worker-agent:vX.Y.Z` both exist with `linux/amd64`
and `linux/arm64` variants labelled `org.opencontainers.image.version=vX.Y.Z`, and
the `argus-worker` wheelhouse tarball and checksum exist for both architectures
(`amd64` and `arm64`).
Only a ready release may get a public GitHub release or move `latest`, because
`install.sh` and the launcher pick the newest GitHub release and then need the
same version of every artifact ([local workers](local-workers.spec.md) 3.4).

The jobs run in this order:

1. `meta`: checks the tag (3.4) and emits `tag`, `notes`, `image` and `owner`.
   It is cheap, so the builds can start together once it passes.
2. In parallel, each needing `meta` and not each other:
   `publish` pushes the API image `vX.Y.Z` only;
   `worker-images` builds `vX.Y.Z-amd64` and `vX.Y.Z-arm64` of
   `argus-worker-agent`, one runner per architecture, probes it offline as
   `uid=1000` (`probe-worker-tools.sh`, including `gitleaks 8.30.1` and base
   delivery tools) before pushing, and pushes both per-arch tags;
   `worker-wheelhouse` builds the `argus-worker` wheelhouse per architecture
   (`amd64` and `arm64`) and hands both pairs to `finalize`.
3. `worker-manifests`: needs `publish` and `worker-images`. Joins the per-arch
   worker images into the `vX.Y.Z` manifest, then inspects both `argus` and
   `argus-worker-agent` and fails unless both platforms and the version label
   are there.
4. `finalize`: first checks both wheelhouse tarballs against their checksums, then
   moves `latest` for both images when the tag is the newest (3.7), then creates
   the GitHub release with `install.sh` and the wheelhouses (or re-attaches them to an
   existing one). It is the only job that does either.

A GHCR push or manifest join (`docker buildx build --push`, `docker push`,
`docker buildx imagetools create`) retries a transient registry error such as
`unknown blob` up to four attempts, waiting 30 s, 60 s and 90 s between them,
before the job fails. The probe still runs before the first push.

If any build or the manifest job fails, `finalize` does not run: the versioned
images may exist but no release is public and `latest` stays where it was. Re-run
the workflow (or dispatch the tag): every step is repeatable. Images and
manifests are rebuilt under the same tag, `latest` is set to the same manifests,
`install.sh` and the wheelhouses are uploaded with `--clobber`, and an existing release keeps its
notes. Every job takes the tag from `meta`, so one run never mixes versions.

## 3.10 One command cuts and tags a release

`make release-auto` (`scripts/release.py --auto`) is the two phases in one run:
prepare the notes PR, wait for it to be green, squash-merge it, pull `main`, then
tag. `--version` passes through to inference. It needs `gh` and refuses before
changing anything when `gh` is missing; the manual two-step flow remains.

Green is `gh pr checks --watch --fail-fast` over the PR's status check rollup.
Because the notes PR only touches `docs/releases/**`, Quality is path-ignored
(3.8) and reports no checks: an empty rollup means nothing to wait for, so the
merge is attempted and branch protection still decides. Failing or cancelled
checks stop the command with the notes branch and PR left open, so the operator
can fix or merge by hand and finish with `make release ARGS=--tag`.

# 4. Open Questions

None.

# 5. Constraints

- `scripts/release.py` uses the standard library only, like
  `scripts/validate_docs.py`, so it runs without `make setup`; `gh` is optional
  and only opens the pull request.
- The notes commit touches only the new notes file; the tag points at the
  commit that added it on `main`, so the image contains its own notes even when
  `main` moves on before the tag is pushed. The tag push skips the local
  pre-push hook (`--no-verify`): it carries no new code and Release CI owns it.
- The workflow's own `GITHUB_TOKEN` (`contents: write`, `packages: write`)
  pushes the image and creates the release; no repository secrets are needed,
  and nothing else in the repository changes per release.

# 6. Implementation Consequences

- `scripts/release.py`, `scripts/test_release.py` (unit tests plus runs against
  a throwaway repository with a bare remote, covering both phases and `--auto`
  with a stub `gh`), `make release`, `make release-auto`.
- `.github/workflows/release.yaml`, `scripts/test_release_workflow.py` (job ordering,
  parallel builds after `meta`, registry retries, and permissions, with negative
  cases).
- `.github/workflows/quality.yaml`: `paths-ignore` for `docs/releases/**` (3.8).
- `deploy/Dockerfile.api`: `ARG`/`ENV ARGUS_VERSION` and OCI labels.
- `argus_api.ops.VERSION` reads `ARGUS_VERSION`.
- `scripts/validate_docs.py`: the `releases/` naming rule and series link.

## Verification boundary

- Commands:
  - `uv run pytest -q -p no:cacheprovider scripts/test_release.py scripts/test_release_workflow.py`
  - `make release ARGS=--dry-run` previews the next release without publishing.
- Verified: unit and fixture level. `scripts/test_release.py` includes one run against a throwaway repository with a bare remote; `scripts/test_release_workflow.py` checks job ordering and permissions in `.github/workflows/release.yaml` statically, with negative cases.
- Not verified: the release workflow on GitHub Actions, image publishing and `latest` moves on a real registry, and an upgrade or rollback on a deployed node.
