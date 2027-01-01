---
status: draft
created: 2027-01-01
updated: 2027-01-01
---

# Workflow security

# 1. Purpose and Scope

The workflows in `.github/workflows/` run pull request code, much of it written by
agents, and publish the images and the installer that operators run. This spec sets the
rules those files follow and the check that enforces them.

Baseline on 2027-01-01: `actionlint` 1.7.12 reports nothing. `zizmor` 1.34.0 (offline)
reports:

| Rule | Count | Where |
| --- | --- | --- |
| `unpinned-uses` | 51 | `quality` 28, `release` 16, `operational-assurance` 7 |
| `artipacked` (checkout leaves its token in `.git/config`) | 23 | `quality` 14, `release` 6, `operational-assurance` 3 |
| `excessive-permissions` | 2 | `release`: `contents: write` and `packages: write` for every job |
| `cache-poisoning` | 2 | `release` (`setup-uv`), `quality` (`actions/cache`) |
| `template-injection` (informational) | 1 | `quality`: `strategy.job-total`, which GitHub sets |

The repository's default workflow token is read/write, Actions may approve pull
requests, and every action from any owner is allowed.

# 2. Non-Goals

- CodeQL, container scanning or dependency review. Dependency auditing stays scheduled
  ([project review recommendations](../drafts/2026-11-06.project-review-recommendations.draft.md)).
- Signing images or publishing provenance attestations.
- The workflows of repositories Argus manages.

# 3. Decisions Made

1. **Actions are pinned by commit.** Every `uses:` of another repository names a full
   commit SHA with the version in a trailing comment (`@<sha> # v7.0.1`). Dependabot's
   existing `github-actions` group keeps both current.
2. **Least privilege per job.** Each workflow sets `permissions: {}` at the top and each
   job declares what it needs. In `release.yaml`:

   | Job | Permissions |
   | --- | --- |
   | `meta`, `worker-wheelhouse` | `contents: read` |
   | `publish`, `worker-images`, `worker-manifests` | `contents: read`, `packages: write` |
   | `finalize` | `contents: write`, `packages: write` |

3. **Checkout keeps no credential.** Every `actions/checkout` sets
   `persist-credentials: false`. The later `git fetch` steps work without one because the
   repository is public. A private fork needs its own change.
4. **A release restores no cache.** `setup-uv` in `release.yaml` sets
   `enable-cache: false`, so a cache entry cannot reach a published wheelhouse. The image
   cache in `quality.yaml` stays: its image is only tested, never pushed. It gets an
   inline `zizmor` ignore with that reason.
5. **One check, locally and in CI.** `make workflow-lint` runs `actionlint` and `zizmor`
   offline at pinned versions. It is part of `make lint`; `scripts/check_changed.py` runs
   it when a file under `.github/workflows/` changes. Any finding fails, whatever its
   severity. An exception is an inline ignore comment with a reason, never a lower
   threshold.
6. **Repository settings.** An admin sets the default workflow token to read-only and
   turns off approval of pull requests by Actions. After decision 1 lands, the admin also
   requires SHA pinning. These settings live outside the repository, so the PR that
   implements this spec records them as an operator step.

# 4. Open Questions

- Whether to restrict allowed actions to GitHub's own and a short list of owners
  (`astral-sh`, `docker`, `pnpm`). Pinning already removes most of the risk.

# 5. Constraints

- No new required service. Both tools run offline once installed.
- Tool versions are pinned in the repository, as `mise.toml` does for `gitleaks`.
- Release behaviour does not change ([releases](releases.spec.md)).

# 6. Implementation Consequences

- PR 1: decisions 1 to 4. Its proof is a clean `zizmor` run and a green `quality` run.
- PR 2: decision 5, with the Makefile target, the changed-only rule and the CI step. It
  updates [changed-only checks](changed-only-checks.spec.md).
- `release.yaml` cannot be exercised by a pull request. Before the next version, dispatch
  it for the newest existing tag: reruns are supported and replace the same assets.

## Verification boundary

- Commands: `uvx zizmor --offline .github/workflows` and
  `uvx --from actionlint-py actionlint`.
- Verified: the baseline above, and the repository settings read through the GitHub API on
  2027-01-01.
- Not verified: nothing is built. The reduced release permissions have not run.
