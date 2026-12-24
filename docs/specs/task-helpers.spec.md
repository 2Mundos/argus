---
status: implemented
created: 2026-11-02
updated: 2026-12-24
---

# Task helpers (`argus-task`)

# 1. Purpose and Scope

Agents spend model turns on mechanical steps: sleeping and re-checking CI, reading a PR's
state across several calls to decide whether it can merge, scrolling raw CI logs to find
the failure, and the push / open-or-update-PR sequence. Each of those turns carries the
whole context, so they cost tokens and slow the attempt down, and while an agent sleeps it
neither notices a steer nor tells the operator what it is waiting for.

This spec adds **`argus-task`**, a deterministic worker helper that does those steps in
one call and returns a short, decided answer. Goals:

- **React to events** (CI finished, review posted, steer, cancel) within one check
  interval, without a model turn per check.
- **Shorten attempts** by replacing multi-turn mechanical sequences with one command.
- **Show waiting** on the dashboard, so a waiting task reads as waiting, not quiet.

In scope: the `argus-task` CLI and its four commands, a file channel between the helper
and the NanoClaw host (`.git/argus/` in the task workspace), the `waiting` progress
milestone, and the task prompt line that points agents at the helper.

Related: [Gitea helper](gitea-helper.spec.md), [GitHub
repositories](github-repositories.spec.md) (the two forge clients this builds on),
[progress milestones](progress-milestones.spec.md), [stall
visibility](stall-visibility.spec.md), [task steering](task-steering.spec.md),
[engines](engines.spec.md).

# 2. Non-Goals

- **No park-and-wake.** The attempt keeps its worker slot while it waits. Ending a turn
  with `WAIT: <condition>` and letting Argus wake a new turn on the event is a separate
  spec (4).
- **No REST or MCP surface.** `pr-ready` and `ci-digest` are worker-only here (4).
- **No approve, conflict resolution or merge outside a grant.** `pr-ready` and `wait` only
  report; `deliver` stops on a rebase conflict. Only `merge` (3.11) can merge, and only for
  an attempt the channel issued a merge authorization for.
- **No waiting on tasks.** A claimed task's dependencies have all `succeeded`
  ([task dependencies](task-dependencies.spec.md) 3.1), so there is nothing to wait for.
- **No enforcement.** Agents are told to prefer the helper; nothing blocks the old way.
- **No new credentials, service, table or loop in Argus.** The helper uses the existing
  forge clients through the OneCLI proxy and never holds a token.
- **No format-specific CI parsers** in this version (3.5).

# 3. Decisions Made

## 3.1 Shape

One file, `packages/worker-tools/argus-task.mjs`, installed in agent images as
`/usr/local/bin/argus-task` beside `gitea-api.mjs` and `github-api.mjs`, which it imports.
It picks the forge client from the repository URL (`repositoryClient`), reads the same
`ARGUS_REPOSITORY_URL` / `--repository` and `ARGUS_REPOSITORIES_JSON` allowlist as the
forge helpers, and adds no HTTP client of its own. It is on `PATH` for the harness and for
every delegated executor.

Commands: `wait`, `pr-ready`, `ci-digest`, `deliver`, `merge`, `attach`, `knowledge`. `attach` and `knowledge write` talk to the Argus channel's files, not to the forge, and need no repository (3.10, 3.12). Every other command is stateless: it
derives everything from the forge, git and its arguments, so a call killed by an engine
timeout loses nothing and the next call carries on.

## 3.2 Output and exit codes

Every command prints exactly one JSON line on stdout; diagnostics go to stderr. Exit codes:

| Code | Meaning |
| --- | --- |
| 0 | Condition met (`wait`), ready (`pr-ready`), done (`ci-digest`, `deliver`), stored with a receipt (`attach`) |
| 10 | Still pending: the wait cap was reached first (`attach`: no receipt yet) |
| 11 | Interrupted: a steer or cancel is pending (3.4) |
| 12 | Not ready (`pr-ready`), stopped on a conflict (`deliver`) or refused (`attach`); `reasons` or the error code says why |
| 1 | Error (forge unreachable, repository not allowlisted, git failure) |
| 2 | Usage error |

No credential appears in stdout, stderr or any file the helper writes.

## 3.3 `wait`

```
argus-task wait ci --pr N [--sha SHA] [--all]
argus-task wait review --pr N [--since CURSOR]
argus-task wait merge --pr N
    [--interval SECONDS] [--max SECONDS]
```

- `ci` watches one commit for the whole call: `--sha` as given, else the PR head read once
  at the first observation, never re-read to retarget. A re-call for the same `on` and
  `ref` without `--sha` reuses the sha stored in a pending `waiting.json` record (3.4) while
  it still is the PR head (a finished wait's record is never reused); if the head moved on, the new first observation is bound and the result
  says `rebound_from: <old sha>`. Every check reads the PR head afresh and returns
  `watched_sha`, `pr_head_sha` and `head_matches` (the head equals the watched sha; an
  abbreviated `--sha` matches by prefix). It fails fast: it returns as soon as one check on
  the watched commit has failed, with `state` `failure`, the checks failed so far, the number
  still `running`, the `diagnostics` below and an `action` (read the diagnostics, fix, push,
  wait again; it names `ci-digest --sha` for more and the checks still running, which the
  new push supersedes), so the worker does not idle while slow jobs finish a run that is
  already red. `--all` restores the whole-run
  wait: it returns only when no check is pending. Success always needs every check
  finished and none failed. Either way it returns only while `head_matches` is true. If the head is another commit the wait keeps
  going, bounded like any wait, with the status "PR head abc1234 is not the watched
  def5678"; it is never done on a commit the PR no longer points at, so a failure on an
  old head is never reported as an outcome. The JSON carries the
  overall `state` and the names of the failed checks of the watched commit only (not other
  commits' contexts); a pending result (`--all`) says how many failed so far. When the wait is done
  it also leaves the outcome (`state`, failed contexts) in the terminal record (3.4). Each check's state is normalized and anything unrecognized, missing or malformed
  (a Gitea `warning`, a status without a state) is `unknown`, never success. The overall
  `state` is the first that applies: `failure` (failure, error, cancelled, timed_out),
  `pending` (pending, queued, in_progress, waiting, requested, running), `unknown`,
  `success` (success, neutral: executed, non-blocking), `skipped` (every check skipped;
  a mix of skipped and success is `success`), or `missing` (no checks). An `unknown`
  result exits 0 with state `unknown`: the wait is over, but the evidence is not a pass.
- A done `ci` wait with state `failure` (fail-fast or `--all`) carries `diagnostics`: the
  `ci-digest` evidence (3.5) of exactly the watched commit within the default 2048 bytes,
  plus `checks`, the failed checks as `{context, state, link?}` (at most 20; `link` is the
  status's or check run's `target_url` under the 3.5 link rule). The fetch stops one request
  timeout (10 s, or half the time left when less remains) before the deadline. After it the
  PR head is read once more: if it moved, the failure belongs to an old head and is no
  outcome; the wait goes on with the "is not the watched" status. Unreadable logs, run or
  job lists, or a fetch out of time keep the failure and say so in the diagnostics (3.5).
  No other state (`success`, `skipped`, `unknown`, `missing`, pending) fetches or carries
  diagnostics. They stay in the command output: the terminal record (3.4) is unchanged.
- `review` returns when a review or comment newer than `--since` appears. The JSON
  carries the new items' ids, authors and kinds (not their bodies; the agent reads those
  with the forge helper) and a `cursor` for the next call.
- `ci` includes agentic-review contexts as CI checks, independent of review-comment policy, and keeps the newest
  status per context. No status at all is "no checks reported yet", still pending.
- A merged or closed PR ends a `ci` wait at once, with `status` `merged` or
  `closed without merge`, `merged` and, when present, `merged_at` and `merge_commit_sha`: no
  further check can ever finish on that PR, so spinning to the cap would leave the worker
  stale exactly when the owner merged. A `wait ci` therefore also reacts to the merge. That
  end carries no CI state, so it writes no terminal record (3.4); the pending one is cleared.
- `wait merge` only observes; it never merges (the authorized step is `argus-task merge`, 3.11). It waits for the PR to become terminal: `merged` (exit 0, `status` `merged`) or
  `closed without merge` (exit 0, `merged: false` — terminal, not success). It carries the
  head it read, and takes no `--sha`: it follows the PR, not a commit.
- The first checks are fast — 3, 6, 12 and 24 s — and then settle on `--interval` (default
  30, minimum 10), which is the ceiling, not a floor. A merge or a finished CI is noticed in
  seconds; a long wait still costs the interval rate. It returns after `--max` seconds at
  most. `--max` defaults to `ARGUS_TASK_WAIT_MAX_S`
  (90 when unset, never above 540) and is clamped to it (3.8). Exit 10 carries a
  one-line status (`"3 of 5 checks running"`) so a re-call costs one short turn.
- Between forge checks it reads the interrupt marker (3.4) once a second, a local file
  read, so a steer ends the wait within a second of the marker.
- One deadline, `start + --max`, bounds the whole wait. Every forge request in a check
  (the PR head lookup and each page of comments, reviews, statuses and check runs)
  re-reads the clock before it starts, is refused once the deadline has passed, and is
  cut to the time left (at most 10 s). Inside a wait the forge client does not retry (the
  next check is the retry), so no backoff can cross the deadline. A network error, 5xx or
  429 counts as still pending, not as a failure; a refused request ends the wait as
  pending (exit 10). A check that finishes at or after the deadline is not reported as
  done: the result is exit 10, never a late success.

## 3.4 The `.git/argus/` file channel

The helper cannot reach Argus: the agent token stays on the NanoClaw host. The host and
the helper talk through two files in `<task workspace>/.git/argus/` instead. Inside `.git`
nothing can be committed, so no exclude rule is needed; the helper finds the directory
with `git rev-parse --absolute-git-dir`, and outside a repository it runs without it.

- **`interrupt`** (host → helper). A native session hands a steer to the agent only when
  the running turn ends. While the session holds an undelivered one, the task-signals relay
  writes `{reason: "steer", at}` on every poll (2 s), never the steer text. `wait` and
  `merge` exit 11 when the marker's `at` is later than the moment that call started, and
  their `next` tells the agent to end its turn. The repeated write also ends a wait that
  starts after the steer arrived. The marker is never deleted: once the steer is taken it
  is no longer refreshed, and an older one does not interrupt a new wait.
- **`waiting.json`** (helper → host). One record, pending or terminal.
  - *Pending.* `wait` writes `{on: "ci"|"review", ref, since}` when it starts, adding `sha`
    (the watched commit, 7-64 hex) once a `ci` wait has one. On exit 10 (the cap) it stays
    for the re-call. A re-call for the same `on` and `ref` keeps `since` and `sha` (3.3), so
    the dashboard timer and the review cursor survive the cap. The host posts it as a
    `waiting` milestone (3.7) when it changed, and again every 5 minutes while it lasts, so
    a long wait never reaches the 20-minute quiet flag.
  - *Terminal.* When a `ci` wait is done, the helper replaces the record with
    `{on, ref, since, sha, outcome: {state, failed}}`: `state` is the overall CI state
    (`failure`, `success`, `skipped` or `unknown`) and `failed` the failed contexts of the
    watched commit (at most 20, each printable ASCII of at most 100 characters; the helper
    replaces other characters with `?` and truncates). The host posts it once as the
    outcome milestone (3.7) and not again on later heartbeats. A record with an `outcome`
    is never continued: a new wait starts a fresh `since` and binds the head anew. A
    `review` wait that is done, a steer (exit 11) and an error remove the file: they have
    no outcome milestone (the API has no kind for them), and a steered agent acts at once
    and its next milestone replaces the `waiting` one.
  - The helper never reads or writes through a symlink there, and the file is best effort:
    a failed write is skipped, the wait carries on and returns the same result, only the
    milestone is lost. A file not modified for 15 minutes is stale and ignored, and so is one
    last modified before the current attempt was claimed: a record a previous attempt left
    in the same workspace is never relayed as this attempt's progress. The host reads only
    the claimed task's workspace and resets its repost state when a new attempt starts.

The workspace belongs to the container, which can swap any directory in it for a symlink
at any moment, so the host treats both files as untrusted. It walks from its own group
directory to `.git/argus` one component at a time, opening each as a directory without
following a symlink, and then reaches the files only through the last open handle
(`/proc/self/fd/N/…`), so nothing is resolved by path again after a check. It writes the
marker through a new temporary file and a rename, opens `waiting.json` non-blocking so a
FIFO is refused instead of hanging the heartbeat, reads at most 4 KiB, and rebuilds the
milestone field by field (`ref` printable ASCII, `since` a past ISO time; an `outcome` only
with a `sha` on a `ci` record, a known `state`, and bounded printable-ASCII `failed`
contexts, else the whole record is refused).

## 3.5 `ci-digest`

```
argus-task ci-digest --pr N | --sha SHA | --run-id RUN_ID [--max-bytes 2048]
```

Finds the failed jobs and steps for one commit (the PR's current head, or a full `--sha`)
or one run, and from each failed job's log keeps the lines that look like errors (`error`,
`failed`, `FAIL`, `Traceback`, `assert`, `panic`, exit-status lines) plus the last 20 lines.
Only runs whose `head_sha` equals the commit (case-insensitive) count, so a run of another
head is never attributed to it. `--max-bytes` (default 2048) bounds the
printed JSON line itself, field names and escaping included: excerpts are added until the
next one would not fit, and `truncated` says something was left out. Each excerpt names
its `run_id`, `job_id`, `job` and failed `step`, so the agent can fetch the full log with
the forge helper when the digest is not enough, and a `link` to the job (else the run)
only when it is an https URL without credentials on the forge's own host, at most 300
characters.

Forge output is untrusted. Every log, job, step and context name is sanitized before it is
printed: ANSI and other control sequences and timestamps are stripped, names are one line,
and secret-looking values (URL credentials, GitHub and AWS tokens, `Authorization` headers,
`Bearer` tokens, `password=`/`token=`/`secret=`/`api_key=` values) become `[REDACTED]`.
A forge error never fails the digest: a log that cannot be read is an excerpt with
`note: "log not read: <code>"`, and a run or job list that cannot be read sets
`diagnostics_unavailable: <code>`; the result still exits 0. Parsers for specific formats (pytest, vitest, ruff, tsc, biome) are added only for
a format this pass handles badly, each with a fixture.

## 3.6 `pr-ready` and `deliver`

`argus-task pr-ready --pr N [--skip-review]` exits 0 or 12 with `reasons` from a closed
set:

| Reason | When |
| --- | --- |
| `ci_running` | A check on the head SHA has not finished |
| `ci_failed` | A check on the head SHA failed |
| `ci_missing` | No check has reported on the head SHA |
| `ci_unknown` | A check on the head SHA reports a state the helper does not recognize (and none is failing or running) |
| `head_moved` | The head changed since the PR read: it is read again after all evidence is loaded, also with `--skip-review`; a ready result names the head checked; call again |
| `review_missing` | No agentic review with a finding count covers the head SHA (`review-findings`) |
| `review_findings` | The agentic review for the head SHA has findings |
| `changes_requested` | A reviewer's latest non-comment review requests changes (dismissed ones are skipped) |
| `not_mergeable` | The forge reports `mergeable: false` |

The review reasons follow the trusted policy in `ARGUS_FORGE_REVIEW` (`required` |
`off`), set by the Argus channel from the claim ([settings](settings.spec.md) 3.12) and
printed as `review_policy` (`required`, `off`, or `unset`):

- `required`, or any other value: `review_missing` and `review_findings` as in the
  table. `--skip-review` is ignored.
- `off`: `review_missing` is never reported; an agentic review that covers the head
  with findings is still `review_findings`. The CI, `changes_requested`,
  `not_mergeable` and `head_moved` reasons are unchanged. `--skip-review` is ignored.
- `unset`, a helper outside an Argus session: `--skip-review` drops both review
  reasons for repositories without agentic review, as before.

Unresolved review threads are not a reason: GitHub's REST API does not expose thread
resolution, and a blocking review already shows as `changes_requested`. It never merges
or approves.

`argus-task deliver [--title T] [--body-file F] [--base B] [--undo-note "<reason>"]` pushes the current branch,
creates the PR or updates the open one for the branch, and prints `{url, number,
head_sha, created}`. If the branch is behind its base it rebases first, only when the
rebase applies cleanly; on a conflict it aborts the rebase it started, leaves the branch
as it was, and exits 12 with `reasons: ["rebase_conflict"]` and the conflicting paths. It
never rewrites a branch except to publish a rebase (3.14), and every push is leased on the remote head
the checks saw (3.14).

With `ARGUS_REVIEW_BEFORE_PR=on` ([settings](settings.spec.md) 3.14) and no open PR for
the branch, `deliver` runs the same checks and push but creates no PR: it prints
`{pushed: true, pr: null, awaiting_review: true, head_sha, branch, base}`, and Argus
opens the PR once independent review approves that head. An open PR for the branch is
still updated.

With `ARGUS_PR_BODY_REFS_ONLY=on` ([settings](settings.spec.md) 3.17) `deliver` reads
`--body-file` before the fetch and push; a closing keyword before an issue or PR
reference (`Closes #N`, `fixes owner/repo#N`, an issue URL) fails the call with code
`pr_body_closing_keyword`, the matched text and the fix "Refs <ref>". Nothing is pushed,
created or updated. A body this call does not change is not read.

`--undo-note` (one line, at most 200 characters) is for pushes nobody reviewed first: a
PR repair or a reviewer fix ([PR steward](pr-steward.spec.md) 3.4). When the push moves
the head of an existing open PR, `deliver` then posts one PR comment with the reason,
the old and new head, and the command that restores the old head
(`git revert --no-edit <old>..<new>` after a fast-forward, or a
`git push --force-with-lease=<branch>:<new> origin <old>:refs/heads/<branch>` after a
rebase). It posts nothing when the head did not move or no open PR existed. A failed
comment shows as `undo_note: "failed"` in the output (`"posted"` otherwise) and never
fails the delivery.

Before any remote update, after any rebase, `deliver` runs, in this order and on the exact
commit it pushes: the path check ([path gate](path-gate.spec.md) 3.4), `make check-changed`,
`gitleaks version`, `make secret-scan`, and last the repository's own `.githooks/pre-push`
when HEAD has one (3.14). Worker checkouts do not enable that hook in Git (their
`core.hooksPath` is the Argus commit-attribution hook), so the gate is in `deliver`. It needs
a clean worktree with no untracked files at HEAD, and it fails closed: a failing check exits
12 with `reasons: ["pre_push_failed"]`, the check name, its exit status and the last bytes of
its output, and nothing is pushed. When the failed check's output matches a missing-dependency
signature, the failure's `action` names the sync to run from the workspace root, then `deliver`
again: `uv sync --frozen --all-packages --group dev` for `No module named 'prometheus_client'`,
`ModuleNotFoundError: No module named 'argus_…'`, or `Failed to spawn: \`ruff|ty|pytest\``;
`pnpm install --frozen-lockfile` for `biome: not found`, pnpm's `Command "biome" not found`
(and the same two shapes for `tsc`, `vitest`, `vite`, `openapi-typescript`) and
`ERR_PNPM_NO_OFFLINE_TARBALL`; both for `Network
connectivity is disabled`. The first signature in that order wins. Offline/DNS fetch failures
(`ERR_PNPM_FETCH`, `ENOTFOUND`, `EAI_AGAIN`, `Temporary failure in name resolution`,
`Failed to download`) produce a distinct network-failure action rather than blaming a missing
binary. `deliver` never runs the sync and never uses `--offline`; other failures keep the
generic action. A missing or unusable `make` or `gitleaks` (including a non-zero `gitleaks
version` probe), or check output reporting a missing runtime binary (`pnpm`, `uv`, `node`,
`python3`, `make`, `gitleaks`, `git` not found on `PATH`, or Corepack attempting an
interactive download of `pnpm`), exits 1 (`pre_push_unavailable`); HEAD or the worktree
changing during the checks is refused (`dirty_worktree`; the `action` names
`argus-task commit` when `ARGUS_GIT_BRIDGE_DIR` offers git-write, otherwise plain
`git commit`). The secret scan always runs, whatever the repository hook does. The checks run
from the top of the worktree with `GIT_*` variables removed, each in its own process group
with a 40 minute limit; the whole group is killed when the check ends, times out or `deliver`
ends, also by SIGKILL (a child that starts its own session escapes this). A file hidden from `git status` (assume-unchanged, skip-worktree) is
refused as `dirty_worktree`. `make hooks` and `--no-verify` are not used.

`merge-base --is-ancestor` exiting 1 means the branch is behind; any other failure is a Git
error. Any other Git failure exits 1 with a bounded error (`git_failed`: subcommand, exit
status, the first bytes of stderr) and no push or PR change. A merge, rebase, cherry-pick or revert
already in progress is refused (`git_operation_in_progress`) and left untouched. A tracked
change in the worktree when a rebase is needed is refused (`dirty_worktree`, with the count
and first paths); nothing is stashed or reset. Only a rebase this invocation started is
aborted; if the abort fails, that is the error.

## 3.7 `waiting` milestone and the outcome that replaces it

[Progress milestones](progress-milestones.spec.md) already has the kinds used; no kind is added.

| Record | `kind` | `data` | Message |
| --- | --- | --- | --- |
| pending | `waiting` | `on`, `ref`, `since` | "Waiting on CI for #412 at abc1234" (a review wait has no commit) |
| `failure` | `ci_failed` | `sha` | "CI failed at abc1234: python, secret-scan" (the failures seen so far; see below) |
| `success` | `ci_passed` | `sha` | "CI passed at abc1234" |
| `skipped` | `ci_passed` | `sha` | "CI skipped at abc1234" (skipped is not a blocker, as in `pr-ready`) |
| `unknown` | `ci_failed` | `sha` | "CI inconclusive at abc1234: unknown" (not a pass) |

A fail-fast wait posts `ci_failed` at the first failure with the failures seen so far. A
later wait on the same commit that sees more failed contexts updates it once; a failed set
that does not grow posts nothing. `pr-ready` (3.6) does not depend on this: a PR with a
failed check is not ready whatever is still running.

The API refuses data keys outside the closed set, so the pending post carries no `sha` (the
message names it) and the failed contexts travel only in the message of `ci_failed`. The
outcome milestone replaces the `waiting` one, so a finished wait never keeps saying
"Waiting on CI"; it is posted once per outcome, not per heartbeat. The dashboard renders a
pending one as "Waiting on CI for #412 · 6 min" from `since`. The next milestone or note with
a kind replaces any of them. A posted milestone renews the quiet clock like any progress
post. The delegate's milestone relay file ([progress milestones](progress-milestones.spec.md)
3.3) never carries `waiting`.

## 3.8 Engines

The helper is a shell command, so every engine reaches it the same way, with no
engine-specific code in the helper:

| Engine | Decision |
| --- | --- |
| Claude | Supported. The image's Claude managed settings set `ARGUS_TASK_WAIT_MAX_S=480`. Claude Code's Bash tool defaults to a 120 s timeout (600 s at most), so the prompt tells the agent to pass a longer timeout; a call cut short loses nothing (3.1). |
| Codex, Cursor, Copilot, OpenCode (custom, local) as executors | Supported at the helper's default of 90 s: `argus-delegate` removes the harness's `ARGUS_TASK_WAIT_MAX_S` for every executor but Claude, until each engine's shell timeout is confirmed (4). |
| Codex or local as harness | Supported at 90 s: managed settings are Claude's only. |

A shorter cap only means more re-calls, each one short turn.

## 3.9 Adoption

Workers have no skill file; their guidance is the task prompt. For a task that can write
to its repository, the repository section gains one line: prefer `argus-task` to sleeping
and re-polling the forge helper, the four commands, exit codes 10, 11 and 12, and the
shell timeout. Images built before this change have no `argus-task`, so the line says to
check `command -v argus-task` first. The delivery-end sentence depends on the grant: a task
the channel may authorize to merge (`taskMayMerge`) is told to finish with `argus-task merge
--pr N` (exit 10 means run it again) and to complete only once the forge shows the PR merged;
any other task is told `wait merge` only observes and never merges.

`argus-task` has no completion subcommand (only `wait`, `pr-ready`, `ci-digest`, `deliver`, `merge`, `attach`).
A native worker completes with its final reply (summary text, then the JSON object when the task
asks for one); it has no `send_message` or `send_file` tool, and `argus-task --help` and the task
specs Argus generates (review and verification children) say so.

## 3.10 `attach`: store a report or delegate output as an artifact

`argus-task attach (--file ABSOLUTE_PATH | --diff REF) [--name NAME] [--role ROLE] [--max SECONDS]` stores
a worker's file as an artifact of the attempt it runs, with no orchestrator and no
credential in the container. Before this, a worker's report or an `argus-delegate --out`
file reached Argus only if the orchestrator read it from the worker, which it cannot.

**Transport.** The container's agent group directory (the directory of
`ARGUS_TASK_LOG_FILE`, `/workspace/agent`) is the file bridge the host channel already
tails. `attach` reads the status file `argus-task-attach-status.json` (the channel offers
capability `artifact-attach`, protocol 1, for the claimed task and attempt, with its size
limit), copies the file into `argus-task-attach-spool/<nonce>` while hashing the copy,
appends one request line to `argus-task-attach.jsonl`, and polls
`argus-task-attach-receipts.jsonl`. The channel
(`integrations/nanoclaw/argus-attach-relay.ts`, started at claim, stopped when the attempt
ends) opens only `spool/<nonce>` (never a path the worker names, no links, one hard link),
hashes what it read, uploads with the host's token through the lease-holder upload,
reads the artifact back and calls the server-side verify, and only then appends the
receipt. The bytes cross the bridge once, as a file; no log line, request or receipt
carries them.

**Patch hand-off (`--diff REF`).** A worker without `repository:write` cannot commit or push.
`attach --diff origin/<base>` runs `git diff --binary REF --` in the current directory, writes the
output into the spool directory (never a path the worker names, so the allowed roots do not apply),
and sends it like a file: default name `changes.diff`, same receipt, size limit, idempotence and
refusals. `REF` must look like a ref (a leading `-` is a usage error, exit 2); a diff with no
tracked changes is `empty_file` (exit 12) and stores nothing; untracked files are not in it (use
`--file`). The temporary diff file is unlinked as soon as it is opened.

**Native bridge location.** The native worker sets `ARGUS_TASK_BRIDGE_DIR` (the bridge directory,
the instance's group directory) and `ARGUS_TASK_ATTACH_ROOTS` (the task checkout) in the container;
`attach` prefers `ARGUS_TASK_BRIDGE_DIR` over `ARGUS_TASK_LOG_FILE`'s directory and the retired
`/workspace/agent` default. Without them `attach` looked in a directory that does not exist on a
native worker and reported `prerequisite_missing`. The Codex `read-only` sandbox (read-only
tasks) leaves no writable path, so the spool cannot be written there: the attach hand-off works
for engines whose sandbox lets the worker write under the group directory (the container's
`/tmp` and the workspace mount); for Codex read-only the narrowest fix is a Codex
`workspace-write` profile whose only writable root is the attach spool, not yet built.

**Receipt.** One JSON line, built by the channel from values it holds:
`{stored, task_id, attempt, artifact_id, name, role, bytes, sha256, duplicate, renamed,
request_id}`. `attach` prints it only after checking that task, attempt, request, size
and SHA-256 are those of the file it sent. A failure prints no stdout and an
`{"error": {"code", "message"}}` line on stderr. The channel keeps the recorded
`artifact_id`s for the attempt; completion lists exactly those in `result.artifacts` and
the worker never types an ID.

**Exit codes** are the table in 3.2: 0 stored; 10 no receipt before the wait (default 20 s,
`--max` clamped to `ARGUS_TASK_WAIT_MAX_S`; the rerun adopts the pending request); 12
refused for `symlink`, `not_regular`, `outside_roots`, `bridge_file`, `empty_file`,
`too_large`, `stale_attempt`, `wrong_task`, `no_active_attempt`, `attempt_ended`,
`attempt_completed` or `invalid_request`; 1 for `prerequisite_missing` (below),
`file_changed`, `upload_failed`, `storage_mismatch`, `invalid_receipt`; 2 usage (relative
path, unknown role).

**Idempotence and names.** The request id is a hash of task, attempt, sanitized name,
role and content hash, so the same file, name and role gives the existing receipt
(`duplicate: true`) without a second artifact. The same name with other bytes is stored
under the hashed-name fallback (`report-<first 8 hex of sha256>.md`, the same
`withHashSuffix` rule as completion) and the receipt says `renamed: true`; artifacts stay
immutable and nothing is overwritten. The default name is the file's base name; names go
through `artifactName` (letters, digits, `.`, `_`, `-`, at most 200 characters).

**Roles** are the API's: `report`, `delegate_report`, `policy_snapshot`, `qa_receipt`,
`other`; none by default. Examples: `--file /workspace/agent/report.md --role report`,
`--file /workspace/project/.argus-delegate/report.md --role delegate_report`.

**File safety.** An absolute path to a regular, non-empty file under the allowed roots
(`ARGUS_TASK_ATTACH_ROOTS`, else `ARGUS_DELEGATE_ROOTS`, else `/workspace`, so sibling
directories and delegate `--out` directories are included); the final component is not a
link, the real path is under a root and is not one of the bridge's files. The size limit is
25 MiB, below the API's `ARGUS_ARTIFACT_MAX_BYTES` because the channel holds the bytes to
upload; the status file carries it. The file is hashed while it is copied and re-checked
(size and mtime of the open handle) afterwards: a file that changed is `file_changed`, and
the channel hashes the spooled copy again. At most 50 requests per attempt.

**Ownership.** The channel serves a request only for the task and attempt it claimed and
only while that claim is current. Another task, another attempt, a late request after the
attempt ended or completed, a malformed field or a wrong protocol gets an error receipt
with its code and uploads nothing. A request whose `request_id` or `nonce` is not well
formed is ignored. Only IDs the channel itself recorded feed `result.artifacts`.

**Missing support.** The status file is absent when the channel predates this feature, no
attempt is active, or the bridge files are not writable. `attach` then exits 1 with
`prerequisite_missing` naming `artifact-attach` and the file it looked for, stores
nothing and says not to ask the orchestrator to read worker-local files. It never reports
success without a receipt.

**Guidance.** Every task prompt (read-only ones too) carries the order: attach each report
or delegate output with `argus-task attach` BEFORE replying `COMPLETE:`; the printed
receipt is the proof; completion then lists the recorded artifacts; no receipt means not
stored. `argus-task attach --help` carries the examples and the exit codes. The native
worker's prompt adds, for a task without `repository:write`, the `attach --diff` hand-off, that
there is no `send_file` or `send_message` tool, and the offline `uv` gate command.

## 3.11 `merge`: the authorized delivery end

`wait merge` only observes (3.3); PR 428 showed a worker that ran `deliver` and `wait merge` and
then waited for a merge nobody performed. `argus-task merge --pr N [--sha S] [--merge-method
merge|squash|rebase] [--interval S] [--max S]` is the one step that merges, in one bounded call.

**Authorization.** An owner-authored `input.delivery.deny_merge: true` vetoes
both grant paths, including conflicts (G7 regression;
[authoring and containment](task-deliverable.spec.md#331-explicit-task-merge-denial)).
The channel clears inherited authorization and forwards an explicit denial;
worker-set grant flags cannot override that denial in the helper. Before any forge request it verifies the channel's per-attempt merge
authorization (`ARGUS_MERGE_AUTH_KEY`, `_TASK`, `_ATTEMPT` and the HMAC `ARGUS_MERGE_AUTHORIZED`,
[GitHub repositories](github-repositories.spec.md) 3.4), the check `argus-github-api merge`
makes. The channel mints it only for a task that may merge (`taskMayMerge`): `auto_merge` with
deliverable `pr_merged`, or an orchestrator-authored `delivery.allow_merge`, plus
`repository:write`. A missing, bare, forged, stale or other-attempt token ends the call with an
error and no request; a `pr_open` or `pr_green` task, a read-only task and a worker-authored
input never get one. A flag or an unverifiable variable is not a grant. The prompt names `merge`
only for such a task (3.9); every other task is told that `wait merge` never merges.

**Gates, re-evaluated on every poll against the current head** (first checks 3 s apart, settling
on `--interval`, cap as in 3.3):

| Observation | Result |
| --- | --- |
| Merged | exit 0, `already_merged`; never a second PUT. A merged PR without a merge commit is an error |
| Closed without merge | exit 12, `blocked: ["pr_closed"]` |
| `--sha` is not the head | exit 12, `head_moved` |
| Failed check | exit 12 at once, `ci_failed` with `diagnostics` for the head (3.3), `action` points at `ci-digest --sha` |
| Every check skipped | exit 12, `ci_not_executed` (skipped is not execution) |
| Running, no checks yet, unknown state, forge error, rate limit | waiting; at the cap exit 10, `waiting` names why |
| Review policy `required` (or unset or unknown) and no zero-finding agentic review of the exact head | waiting `review_missing` |
| Agentic review findings on the head, even with policy `off` | exit 12, `review_findings` |
| Standing changes-requested review | exit 12, `changes_requested` |
| `mergeable_state` `blocked`, `behind`, `dirty`, `draft`, or `mergeable: false` | exit 12, `merge_<state>` or `not_mergeable` |
| `mergeable_state` not `clean`/`has_hooks` (unknown, null) | waiting `mergeability_unknown` |

The forge review policy is `ARGUS_FORGE_REVIEW` (settings 3.12). The independent task review
(`review.independent`, run by Argus after `COMPLETE`), manual task acceptance and the forge
agentic review are different gates: `merge` neither waits for nor substitutes the first two, and
a disabled task review never relaxes branch protection, required reviews or checks, all of which
GitHub enforces on the PUT too.

**Contradictory check runs.** GitHub can report a check run as `in_progress` while it carries a
`conclusion` and `completed_at` (PR 428). The client marks such a run `contradictory` and keeps it
pending; `merge` accepts it only when its own workflow run (from `details_url`), read from the
forge, is `completed`/`success` for this exact head. Otherwise the state is unknown (`ci_contradictory`):
waiting, never success. Fixture: `argus-task-merge.test.mjs`.

**Failure diagnostics.** A `ci_failed` head gets the same `diagnostics` and head re-read as a
failed `wait ci` (3.3). Every gate reads the current head's statuses only, so a failure on an
old head never blocks or is reported for a newer one; if the head moved during the fetch, the
new head is gated at the next poll instead.

**Merge.** When every gate holds, it re-reads the PR, confirms the head is unchanged, checks the
steer marker and the budget, then calls `mergePullRequest` (PUT `/pulls/N/merge` with the head
SHA, 30 s grace) and reads the PR back: merged, with a merge commit. The output is `{merged: true,
merged_this_call, pr_head_sha, merge_commit_sha, merged_at}`. A head that moves before the PUT is
re-gated, not merged. If the forge refuses the PUT, the PR is read again: merged means success,
otherwise exit 12 `merge_refused` with the error and no retry. A transient error during the PUT
is retried by the next poll, which sees the PR merged if the first request landed, so a re-run
after a cap, a steer or an ambiguous response never merges twice. A steer ends the call with exit
11 before any further request; the `waiting.json` record is `on: merge` while pending.

## 3.12 `knowledge write`: publish a page as the worker

`argus-task knowledge write --title T [--summary S] [--tag X]... (--body-file F | --body-stdin)
[--reason R] [--project P] [--max SECONDS]` creates a knowledge page authored as the
worker's own agent (`agent:<id>`), which is what the `knowledge` deliverable looks for
([task deliverable](task-deliverable.spec.md)). A worker holds no Argus credential and the
completion gate accepts no other author, so before this a `knowledge` task could not be
completed from the container.

**Transport.** The same file bridge as `attach` (3.10) with its own files: status
`argus-task-knowledge-status.json` (capability `knowledge-write`, protocol 1, the body size
limit of 200 000 bytes, tag limits), spool `argus-task-knowledge-spool/<nonce>`, requests
`argus-task-knowledge.jsonl`, receipts `argus-task-knowledge-receipts.jsonl`. The body is
the spooled file (from `--body-file`, under the allowed roots as for `attach`, or stdin);
title, summary, tags, reason and project ride in the request line. The host (NanoClaw:
`argus-knowledge-relay.ts` on the shared `argus-spool-relay.ts`; native worker:
`relays/knowledge.py` on `relays/spool.py`) checks task, attempt, field bounds, UTF-8 and
the SHA-256 of the spooled copy, then calls `POST /knowledge/pages` with the worker's own
credentials, `sources: [{type: task, ref: <task id>}]`, `project` defaulting to the task's
project and `reason` defaulting to a line naming the task. The write policy applies
unchanged: the receipt says `status` `published` (with `page_id`, `revision`) or
`proposed` (with `proposal_id`); a proposal by the worker also satisfies the gate.

**Receipt, exit codes, ownership, idempotence.** As for `attach`: one line built by the host
from what the API recorded, checked by the helper against its request; 0 stored, 10 no
receipt yet (the rerun adopts the pending request), 12 refused (`invalid_request`,
`empty_file`, `too_large`, `stale_attempt`, `wrong_task`, `no_active_attempt`, ...), 1 for
`prerequisite_missing` and API failures (the error says `retryable`), 2 usage. The request
id hashes the task, attempt, every field and the body, so the same request returns the
same receipt and writes one page; at most 20 requests per attempt. A retryable API failure
does not use up the allowance. No relaxation of the gate: a page written by another agent
or before the claim does not count, and the refusal names this command.

**Engines.** Every engine reaches it through `argus-task` on `PATH`; both hosts serve the
bridge, so the native Python worker and NanoClaw behave alike. The `knowledge` deliverable
rule in the task prompt (`argus.ts` and `delivery.py`) and the NanoClaw `KNOWLEDGE_GUIDANCE`
name the command. No API, schema or MCP tool change: orchestrators keep `write_knowledge`.

## 3.13 `commit` and bridged `deliver`: guarded git writes under read-only `.git`

Under Codex's `workspace-write` Bubblewrap sandbox, `<workdir>/.git` is mounted read-only
and network is restricted ([native worker](native-worker.spec.md) 3.11), so direct
`git add`/`git commit`/`git fetch` fail with `Read-only file system`.

- **`argus-task commit (--message TEXT | --message-file PATH | --message-stdin) (--all | --path PATH...) [--max SECONDS]`**
  stages and commits changes through the host-side `GitBridgeRelay` over the dedicated
  per-attempt directory `ARGUS_GIT_BRIDGE_DIR` (`<group_dir>/argus-task-git-bridge`, files
  `argus-task-git-status.json`, `argus-task-git.jsonl`, `argus-task-git-receipts.jsonl`,
  `argus-task-git-spool/`). Read-only tasks never receive the directory or status file and
  fail closed. The host enforces workspace/branch/config/hooksPath integrity, relative path
  containment (never `.git`), host-resolved author/committer identity, and prohibited
  co-author trailer rejection before running hardened host git.
- **Bridged `argus-task deliver`.** When `ARGUS_GIT_BRIDGE_DIR` is set and its status file
  advertises `capability: "git-write"` with `sync` and `publish`, `deliver` performs
  read-only checks locally, calls bridge `sync` (fetch base + clean rebase on host; the
  receipt carries `remote_sha`, the task branch's head on the remote or null), runs
  `prePushChecks` (3.6, with the repository hook of 3.14) inside the sandboxed container on
  the exact synced `HEAD`, and calls bridge `publish` (host verifies exact `HEAD`, clean tree,
  an unmoved remote head, `pr_body_refs_only`, outgoing commit attribution, pushes
  `<verified sha>:refs/heads/<task_branch>` through the Credential Proxy, reads the branch
  back, creates or updates the PR through the Credential Proxy, and immediately posts `pr_opened`
  progress to Argus so the PR is bound before `wait ci`).
- **Mediated forge reads (`forge_read`) and read-only `.git` signals.** Under Codex's
  network-isolated `workspace-write` sandbox, direct `createGatewayFetch` calls from
  `wait`, `pr-ready`, and `ci-digest` fail with kernel `EPERM` / `network_error`, and
  `.git/argus/waiting.json` is not writable. When `ARGUS_GIT_BRIDGE_DIR` advertises
  `forge_read`, `wait`, `pr-ready`, and `ci-digest` validate `--repository` against the
  task allowlist and route strictly read-only `GET` requests over the host
  `GitBridgeRelay` (`forge_read`, using a fresh `request_id` per poll so polling never
  reuses a stale receipt). The host enforces a closed allowlist of 11 repo-scoped read
  paths and typed query parameters for the attempt's bound repository only (never raw
  URLs or non-GET methods), executes them through the attempt's Credential Proxy with
  bounded timeouts and response sizes (stripping 401/403 bodies and non-allowlisted
  headers, and allowing redirects only for `/actions/jobs/<id>/logs` to signed storage
  hosts), and returns response bytes via symlink-safe `argus-task-git-responses/` files.
  When `<git_dir>/argus/waiting.json` is not writable, `wait` and `merge` fall back to
  `<ARGUS_GIT_BRIDGE_DIR>/waiting.json` (read by `TaskSignalsRelay` with the same
  symlink-safe `O_NOFOLLOW` checks) while keeping `interrupt` readable from
  `<git_dir>/argus/interrupt`. Without `ARGUS_GIT_BRIDGE_DIR`, all commands use the
  direct forge helper path unchanged.

## 3.14 The repository pre-push hook

`make check-changed` means what each repository makes it mean: in Argus it runs the checks, in
another repository it may only list the affected CI jobs. A green `make check-changed` is
therefore not evidence that a repository's gates ran. When HEAD has `.githooks/pre-push`,
`deliver` runs it as the last check, on both paths: direct (Claude and every engine whose `.git`
is writable) and bridged (Codex).

**Where it runs.** Only in `argus-task`, as the unprivileged task user inside the task
container, and under Codex inside its command sandbox (`.git` read-only, no network). The host
never runs it: host git passes `core.hooksPath=/dev/null`, and the bridge has no operation that
runs a check. `argus-task` refuses to run it as root. The container is the boundary; the hook is
repository code, as trusted as `make check-changed`, and no more. Its environment is that of the
session without `GIT_*`, `ARGUS_*`, engine variables (`CLAUDE*`, `CODEX*`, `ANTHROPIC_*`,
`OPENAI_*`), `KUBECONFIG`, names that look like a credential, and any value holding a URL with
user info; the commit identity (`ARGUS_GIT_AUTHOR_NAME`, `_EMAIL`) stays, because the worker git
front refuses commits without it. The last pattern is the credential proxy, so a hook has no
authenticated network: install dependencies before `deliver`. This keeps credentials from being
handed to the hook; it does not hide them from a hostile process of the same user, which the
agent's own commands already are.

**When it applies.** The hook is judged at HEAD, not by what lies on disk:

| `.githooks/pre-push` | Result |
| --- | --- |
| Not in HEAD and not on disk | Fallback (below) |
| Regular file, mode 100755 at HEAD, same bytes and executable on disk | It runs |
| Symlink, or below a symlinked `.githooks`; not tracked (also when ignored); not executable | `pre_push_hook_unsafe`, nothing is pushed |

Git ignores a non-executable hook with a hint. `deliver` refuses instead: a gate that is present
but silently off is the failure this section exists for. The way out is a commit that fixes or
removes the hook, which reviewers see; a hook the branch changed or removed relative to the base
is reported as `changed_from_base: true`.

**Git's contract.** The hook starts in the top of the worktree with the arguments `origin <push
URL>` (user info removed from an http URL) and one stdin line, as for `git push origin
<branch>`:

    refs/heads/<branch> <verified HEAD> refs/heads/<branch> <remote head>

The remote head is read from the remote after the rebase. For a new branch it is all zeros. A
remote head whose object is not available here is a commit this clone has never seen: Git would
run the hook with that OID and then reject the push; `deliver` refuses first (`remote_moved`,
below), so no check runs for a push that cannot happen.

One case differs from Git on purpose. When the remote branch is already at HEAD, Git runs the
hook with empty stdin, and most hooks then check nothing. Nothing tells `deliver` whether that
push went through the gate, so the hook gets the line of a new branch; the result says
`already_published: true`. This does not undo a raw `git push` past `deliver`: as with Git,
commits already in the remote head are outside the range a later push hands the hook, and a hook
that looks only for commits on no remote finds none. Exit 0 passes, anything else fails the
delivery with `pre_push_failed` and the end of the output, redacted. A timeout adds `timed_out:
true`. A hook that cannot be started is `pre_push_unavailable`.

**Bound to one commit.** HEAD, the branch, a clean worktree and the Git configuration are read
before the first check and again after the last; any difference is `dirty_worktree` and nothing
is pushed. No result is kept: every `deliver` syncs and checks again, and the bridge requests
use a fresh id each time, so an earlier receipt never answers for a later run. The push is
leased on the remote head the hook was given (`--force-with-lease=<ref>:<oid>`, empty for a new
branch). That head must be an ancestor of HEAD, or of what the branch was before a rebase that
`deliver` made, or asked for on a conflict. Having fetched a commit is not enough, so commits of
others are never overwritten. Otherwise, or when the remote moves while the checks run, the
error is `remote_moved`. The replaced heads are kept as `refs/argus/replaced/<branch>/<oid>`
until the branch is published, by the direct path and the bridge alike, so a hook that fails
after the rebase can be fixed and delivered again, also in a later attempt on the same workspace
(a checkpoint restored elsewhere does not carry them). A push that reports an error but landed
counts as published. After the push the branch is read back and must be the verified commit
(`publish_mismatch`), before any PR is created or updated. The host pushes the verified SHA
itself; the direct path pushes `HEAD`, because the worker git front accepts only branch sources:
it reads HEAD again right before and relies on the read-back for the moment that is left.

**Not run twice.** `git push` in a worker checkout finds only the Argus hook directory, which
has no `pre-push`. `make check-changed` and the secret scan still run beside a hook that calls
them itself: whether it does cannot be known from outside, and dropping them would drop a gate.
In Argus the pass record makes the second `make check-changed` cheap where `.git` is writable.

**Fallback without a hook.** The checks of 3.6 run and must pass, the secret scan included. The
result says `repository_hook: {status: "absent", note}`, and the note states that these checks
do not show that repository-specific gates ran. With a hook the result says `{path, status:
"passed"}`; in a failed delivery `status` is `failed`, or `not_run` when an earlier check
stopped it. Hooks elsewhere (`.husky`, `lefthook`, a user's `core.hooksPath`) are not looked
for: name them from `.githooks/pre-push`.

# 4. Open Questions

- **Shell timeouts of Codex, Cursor and Copilot.** Not confirmed from this repository;
  each needs a check against its CLI before its default moves above 90 s.
- **Park-and-wake.** A `WAIT:` outcome that frees the worker slot and wakes a new turn on
  the event. It needs lease, scheduling and resume rules; same-session resume exists only
  for Claude ([quota resume](quota-resume.spec.md)).
- **REST and MCP.** `pr-ready` and `ci-digest` would help orchestrators. Exposing them
  means moving the logic behind a Python service function the helper also calls.
- **Measured savings.** No baseline is taken. After rollout, compare turns and tokens per
  attempt in the [cost view](cost-view.spec.md) for tasks that deliver a PR.

# 5. Constraints

- Single node: no new service, table, migration or background loop. Argus changes are the
  `waiting` kind and the host channel's two files.
- No credentials in the container. The helper uses the forge helpers' proxy path; it has
  no token parameter and no direct network fallback.
- Forge load: a waiting task makes at most one forge read per interval (120 per hour at
  the default), well under GitHub's 5,000 per hour per token.
- Tests are deterministic: a fake forge and an injected clock, no sleeps or real
  intervals; `deliver` runs against real temporary git repositories. Covered: each
  `wait` condition, a failure while other checks run, a 5xx without retry, the cap
  clamp, interrupt by a newer marker and not an older one, the `pr-ready` reasons
  including a moved head, digest deduplication and the printed-size bound, failure
  diagnostics (a pending check that fails with its sanitized excerpt and redacted tokens,
  several failures within the budget, a head that moves during the fetch, runs of other
  heads ignored, unreadable logs and run lists, a fetch out of time, none for success or
  unknown), `merge` gating only the current head (an old head's failure with a green new
  head merges that head; a green head replaced by a failed or pending one is refused),
  `ci-digest --sha`, the host ignoring an earlier attempt's or another task's record, `deliver` on
  a clean rebase and on a conflict, the pre-push gate (order, the rebased commit, a failing check or scanner, a dirty tree; no push on failure), the repository hook (see the verification boundary), the `waiting` kind validation, the host's symlink
  refusals at each component, FIFOs, stale records and repost timing. `attach`
  (`argus-task-attach.test.mjs`, the real CLI against the real bridge with a fake store
  that keeps the bytes): the receipt and its checks, same-bytes retry, the hashed-name
  fallback, the pending exit and adoption, the wait cap, a forged receipt, an ended attempt,
  each file refusal, usage errors, missing support, stale, cross-task, late and malformed
  requests, a spool symlink and bytes that differ from the request, and every example in
  `--help`. `tests/test_attach_packaging.py` pins the install, the image paths, the shared
  file names and roles, and the guidance wording.

# 6. Implementation Consequences

- `packages/worker-tools/argus-task.mjs`, `argus-task.test.mjs` and `argus-task-merge.test.mjs` (run by the root
  `pnpm test`); `github-api.mjs` flags contradictory check runs and `gitea-api.mjs` exports the
  merge-authorization check for `merge` (3.11). It ships through the tools layer (`Dockerfile.tools-layer`, staged by
  `install-gitea-api.sh stage-tools-ctx`), which provisioning applies to every agent
  image, and the Radar project layer; the CI tools-layer smoke checks the binary.
- `ProgressKind.WAITING` and its validation in `argus_core.tasks`; the OpenAPI client is
  regenerated; the dashboard renders it (`milestones.tsx`); MCP `report_progress` lists it.
- NanoClaw channel: `argus-task-signals.ts` (marker, record reader, repost timing), called
  from `deliverSteers` and the heartbeat in `argus.ts`; installed by `install.sh`.
- `attach` (3.10): `argus-attach-relay.ts` (installed by `install.sh`), `startAttachRelay`
  and `storeAttachment` in `argus.ts`, and `ATTACH_GUIDANCE` in the task prompt. No Argus
  API, schema, MCP tool or tool-description change.
- `knowledge write` (3.12): `argus-knowledge-relay.ts` and `argus-spool-relay.ts` (shared with
  `argus-attach-relay.ts`, installed by `install.sh`), `startKnowledgeRelay` and `storeKnowledge`
  in `argus.ts`; `relays/knowledge.py` and `relays/spool.py` wired in `hooks.py`;
  `ArgusClient.write_knowledge`. Tests: `argus-task-knowledge.test.mjs`, `argus.test.ts`,
  `test_relays_knowledge.py`, `test_task_deliverable.py`.
- `claude-managed-settings.json` sets the Claude cap; `argus-delegate` drops it for
  other executors (`waitCapEnv`).
- The repository section of the task prompt (3.9).
- **Merged code is not a live rollout.** Running containers keep their image, and the
  host channel changes with the next `install.sh`. Rollout is an image rebuild and a
  channel install, a canary on one worker (`argus-task --help` lists `merge`, `pr-ready` and
  `ci-digest` against an open PR, a `wait ci` that a steer interrupts, the `waiting`
  milestone on the task card), then recreating the remaining workers. Roll back by
  redeploying the previous image.

## Verification boundary

- Commands: `make test` (runs `packages/worker-tools/argus-task.test.mjs`, `argus-task-merge.test.mjs`, `argus-task-attach.test.mjs` and `argus-task-signals.test.ts`); `uv run pytest -q -p no:cacheprovider integrations/nanoclaw/tests/test_attach_packaging.py`.
- Verified: unit and fixture level with a fake forge, an injected clock and a fake store; the attach CLI runs against the real bridge with a fake store.
- Verified for the repository hook (3.14): the direct path in `argus-task.test.mjs` on real
  temporary repositories (parity with what `git push` gives the same hook, failure, timeout,
  unsafe hooks, mutation, remote races, credentials, a changed-files hook and a Node hook);
  the bridged path in `apps/worker/tests/test_delivery_toolchain.py` with the real host relay
  outside a kernel sandbox, once under Landlock and seccomp (CI) and once under `codex sandbox`
  with the adapter's settings (skipped where the Codex CLI or user namespaces are missing, as in
  CI); the lease and the unpublished rebase in `test_relays_git_bridge.py`; and the direct path as
  uid 1000 without network in the worker image by `probe-argus-delivery.sh` (CI `worker-agent`).
- Not verified: a real forge or CI provider, real harness CLIs with a model turn, another
  project's own hook in its runtime image, and production.
