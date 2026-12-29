---
status: implemented
created: 2026-10-27
updated: 2026-12-29
---

# GitHub repositories

# 1. Purpose and Scope

GitHub is the second repository provider beside Gitea, with the same model: the
project's [forge integration](forge-integrations.spec.md), delivered per attempt,
credentials injected by the [credential proxy](credential-proxy.spec.md) and never seen by
the worker, and a
credential-free helper, `argus-github-api`, with the full command matrix of the
[Gitea helper](gitea-helper.spec.md).

In scope: the `github` forge credential, provider choice per repository, injection
for github.com, `argus-github-api`, the task prompt, the host-side preflight, the `argus-delegate` CI probe, and delivery
PR-state reads ([task delivery](task-delivery.spec.md)).

# 2. Non-Goals

- No GitHub Enterprise Server. Only `https://github.com/{owner}/{repo}`; any other host
  stays Gitea.
- No GitHub App. The credential is a fine-grained personal access token, rotated by
  hand like the Gitea PAT; minting hourly installation tokens is out of scope.
- No `gh` CLI in agent images: it needs a token in its environment and reaches any
  endpoint.
- No change to the Gitea path: `argus-gitea-api` keeps its commands, output and exit
  codes; Gitea credentials and injection are unchanged.
- No approve, admin, token, secret, webhook or repository-settings command, as for
  Gitea. `merge` and `pr-review-request` exist only on `argus-github-api` (3.4).

# 3. Decisions Made

## 3.1 The provider follows the repository host

A repository on host `github.com` is a `github` repository; every other host is
`gitea`. The rule lives in one function per language (`repository_provider` in
`argus_core.accounts`, `repositoryProvider` in `github-api.mjs`) and nothing else
decides it. A forge integration is bound to its repository's host ([forge
integrations](forge-integrations.spec.md) 3.2), and the proxy scopes a credential to its own host and repository, so a GitHub task never receives
a Gitea token and the reverse.

## 3.2 Credential

A `forge` integration on host `github.com`: the token only, single-line, in SOPS
like every credential; there is no username (Git authenticates with a fixed one,
3.3). The operator creates the token for the bot or service identity, limited to
the project's repository, with repository permissions: Contents read/write, Pull
requests read/write, Issues read/write, Commit statuses read, Checks read, Actions
read, Metadata read. The dashboard's forge form shows one token field for it.

## 3.3 Injection

The [credential proxy](credential-proxy.spec.md) 3.3 injects the same two scopes as for
Gitea, with GitHub's hosts and formats:

| Scope | Host | Path | Header |
| --- | --- | --- | --- |
| REST | `api.github.com` | `/repos/{owner}/{repo}/*` | `Authorization: Bearer <token>` |
| Git | `github.com` | `/{owner}/{repo}.git/*` | `Authorization: Basic base64(x-access-token:<token>)` |

The REST host differs from the clone host, so the REST rule cannot match a Git path and
the reverse. Owner and repository names are compared case-insensitively, as GitHub does,
so any spelling of the one repository works and no other repository matches. The token is
never in the task, env, prompt or logs, and access ends with the attempt.

## 3.4 `argus-github-api`

A separate binary with the CLI of `argus-gitea-api`: the same commands, options,
envelopes, error JSON, exit codes, retry and readback rules, allowlist
(`ARGUS_REPOSITORIES_JSON`), proxy-only transport and `--out` safety. It refuses a
repository whose host is not `github.com` (`policy_denied`). It is `github-api.mjs`, a
`GitHubApi` subclass of `GiteaApi` that overrides the endpoint layer and imports the
shared plumbing from `gitea-api.mjs`; both files are installed side by side.

Where GitHub differs, the helper adapts and the difference is visible in `--help`:

| Area | GitHub behaviour |
| --- | --- |
| Base | `https://api.github.com/repos/{owner}/{repo}`, header `X-GitHub-Api-Version: 2022-11-28`. |
| Lists | `per_page` instead of `limit` (still 1..50). |
| CI | `status` and `statuses` add the head SHA's **check runs** (GitHub Actions report there, not as statuses) and a `combined_state` over both. Each entry is normalized first: a status is `failure` (`failure`, `error`, `cancelled`, `timed_out`), `pending`, `success`, `neutral`, `skipped` or `unknown`; a check run is `failure` (conclusion `failure`, `timed_out`, `cancelled`, `action_required` or `startup_failure`), `pending` (status `pending`, `queued`, `in_progress`, `waiting` or `requested`), `success`, `neutral`, `skipped`, or `unknown` (a completed run with a missing or unrecognized conclusion such as `stale`, or a missing or unrecognized status). `combined_state` is `failure` if any entry fails; else `pending` if any is pending; else `unknown` if any is unknown; else `success` if any is `success` or `neutral`; else `skipped` when all are skipped; `null` with no entries. Unrecognized evidence is never a pass. A check run that reports `in_progress` (or any non-completed status) while carrying a `conclusion` or `completed_at` is contradictory (PR 428): it stays `pending`, and `ciStatuses` marks it `contradictory` with the `run_id` of its workflow run, so `argus-task merge` can accept it only when that run is `completed`/`success` for the same head (task helpers 3.11). `ciStatuses` (used by `argus-task`) returns the same per-entry states. |
| Issues | `issue-list --type` filters client-side on `pull_request` (pages can come back short). `--q` and `--before` are refused (`usage`): the search API is outside the repository path the proxy authorizes. |
| Comments | `comment-list --before` is refused (`usage`). |
| Statuses | `statuses --state/--sort` are refused (`usage`). |
| Labels | Sent by name, still validated against the repository's labels. Removal replaces the issue's label set (`PUT`), so no label name is ever a path segment. |
| Reviews | Inline comments keep the Gitea input (`path`, `body`, `new_position` or `old_position`) and are sent as `line` with `side` `RIGHT` or `LEFT`. |
| Diff | `GET /pulls/{n}` with `Accept: application/vnd.github.diff`. |
| Downloads | Job logs and artifact zips redirect to signed storage. A hop is followed only to HTTPS, no userinfo, a query string present, and a host under `actions.githubusercontent.com` or `blob.core.windows.net`; it sends `Accept` only. Anything else is `policy_denied`. |
| Review gate | `review-findings` also considers check runs whose name mentions the agentic review. |
| Rate limits | A 403 with `x-ratelimit-remaining: 0` is `rate_limited` (exit 8). |

`argus-github-api merge --number N --sha SHA [--merge-method merge|squash|rebase]`
(default `merge`) merges through `GitHubApi.mergePullRequest`. It runs only when the
Argus channel issued an authorization for the running attempt. When the claim
authorizes a merge (deliverable `pr_merged` with `auto_merge`, or `allow_merge` from an
orchestrator-origin task) and the task has `repository:write`, the worker sets four
variables in its environment at the start of the attempt: `ARGUS_MERGE_AUTH_KEY` (a random
per-attempt key), `ARGUS_MERGE_AUTH_TASK`, `ARGUS_MERGE_AUTH_ATTEMPT`, and
`ARGUS_MERGE_AUTHORIZED`, the lowercase hex HMAC-SHA256 of `merge:<task>:<attempt>` under the
key. It clears all four (and any preset values) for every other task and when the attempt
ends. It is minted by `delivery.py` in `apps/worker` at the start of each attempt, from the claim's merge
grant, so every attempt has a new key and a new token, and an attempt without the grant
carries none. It reaches the agent through the session's environment.
A `pr_green` attempt does not qualify through `auto_merge` alone, but a trusted
`input.delivery.allow_merge === true` can authorize it with `repository:write`. The command
recomputes the token and compares it in constant time. Without
`ARGUS_MERGE_AUTHORIZED` it fails `policy_denied` with "merge is not authorized for this
task"; with it but without the key, task or attempt, with "merge authorization was not issued
by the Argus channel for this attempt"; with a token that does not match, with "merge
authorization is stale or was not issued for this attempt". No request is sent. The variables
live in the same session environment the worker shell can read, so this gate refuses bare or
stale values and makes self-authorization a deliberate act; it is not a secrecy boundary. It reads the PR
first and fails `conflict` if the PR is not open, is already merged, or its head SHA
differs from `--sha` (re-run the gates on the new head). Then it sends
`PUT /pulls/{n}/merge` with `{sha, merge_method}` through `GitHubApi.mutate`; after an
ambiguous failure it reconciles by reading the PR. The output is the PR read back, which
must be merged with a non-empty `merge_commit_sha`, else `bad_response`. `argus-gitea-api`
has no `merge` command and fails `policy_denied` for it.

`argus-github-api pr-review-request --number N [--reviewer LOGIN]...` (`--pr` is an alias of
`--number`) asks for reviews through `GitHubApi.requestReviewers`; `--reviewer` repeats and
defaults to `copilot-pull-request-reviewer[bot]`, a default the command summary states.
Before any request each login must match a GitHub login (optionally ending in `[bot]`), else
`usage`; logins are de-duplicated case-insensitively, and a missing repository is
`policy_denied`. It reads the PR first and fails `policy_denied` ("merged" or "closed" in the
message) unless it is open. Then it sends one `POST /pulls/{n}/requested_reviewers` with
`{reviewers}` through `GitHubApi.mutate` (no team reviewers); after an ambiguous failure it
reconciles by reading the PR, which must list every requested login. The output is
`{pr_number, requested_reviewers}` from a fresh read of the PR, never from the arguments; a
read-back without a `requested_reviewers` array is `bad_response`. `argus-gitea-api` does not
have the command.

## 3.5 Callers pick the client by host

`github-api.mjs` exports `repositoryClient(url, allowlist, fetch?)`, which returns a
`GitHubApi` or a `GiteaApi` per 3.1. The `argus-delegate` CI probe uses it. The worker's preflight does
not: it runs plain git through the proxy ([failure classes](failure-classes.spec.md)
3.3.1). Both clients expose `ciStatuses(sha)`: Gitea
returns its statuses as before; GitHub returns statuses plus check runs mapped to
`{id, context, state}`, so `milestones.mjs` reduces either without knowing the forge.

The task prompt names the helper of the task's provider (`argus-github-api` or
`argus-gitea-api`) and, for merge-authorized GitHub tasks, the GitHub merge call.

## 3.6 Delivery reads

`PrChecker` reads a GitHub PR from `https://api.github.com/repos/{owner}/{repo}/pulls/{n}`
with `Authorization: Bearer` and the repository's forge integration ([forge
integrations](forge-integrations.spec.md) 3.5); Gitea PRs keep Basic auth. A GitHub PR URL is
`https://github.com/{owner}/{repo}/pull/{n}`. The rest of [task
delivery](task-delivery.spec.md) (allowlist, timeout, coalescing, `unknown` on failure)
holds.

# 4. Open Questions

1. The egress proxy must reach the signed storage hosts of 3.4 for `job-logs` and
   `artifact-download`; verify on the first canary.
2. Fine-grained PAT permission names change over time; confirm the list in 3.2 against
   GitHub's settings page when the first token is created.

# 5. Constraints

- `github-api.mjs` depends on `gitea-api.mjs` and `undici` only, Node 22. Every install
  path that places `argus-gitea-api` also places `gitea-api.mjs`, `github-api.mjs` and
  `argus-github-api` in `/usr/local/bin`.
- `gitea-api.mjs` changes are hooks only (product name, header and paging hooks, a
  redirect policy method, the reported-spelling hook of 3.3, the `main` options); its
  output for Gitea is unchanged and its tests stay green unmodified.
- Tests are offline: `github-api.test.mjs` with a mocked fetch, API tests for validation, leasing and delivery reads.

# 6. Implementation Consequences

- `packages/core`: `REPOSITORY_PROVIDERS`, `repository_provider`, `role_accepts`.
- `apps/api`: `PrChecker` per provider; the credential itself is a forge integration.
- `apps/dashboard`: the forge form's token-only variant for github.com.
- `packages/worker-tools`: `github-api.mjs` (+ `.d.mts`, tests) and the `argus-delegate`
  probe; `apps/worker/src/argus_worker/workspace/repository.py` and `preflight.py`; the
  tools layer and its CI smoke.
- Rollout is the Gitea helper's: rebuild the agent image or tools layer, canary
  `argus-github-api --help`, `repo-get`, `status --pr N` on one worker, then recreate the
  rest. 

## Verification boundary

- Commands:
    - `uv run pytest -q -p no:cacheprovider apps/api/tests/test_project_repository.py`
  - `pnpm test` runs `packages/worker-tools/github-api.test.mjs` among others.
  - `make test` runs the whole Python and Node suite.
- Verified: fixture and fake-API level only: `github-api.test.mjs` with a mocked fetch, and API tests for repository validation and leasing.
- Not verified: calls to the real GitHub API with a real token; the worker rollout in the spec (recreated instances, a `github.com` forge integration) on a real node; the dashboard form in a real browser; production.
