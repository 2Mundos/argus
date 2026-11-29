---
status: implemented
created: 2026-10-20
updated: 2026-11-29
---

# Progress milestones

# 1. Purpose and Scope

A task card must show what actually happened, not what an agent last said. A free-text
note such as "Delegating implementation now" stays on the card for as long as the agent
is quiet, even when a commit and a pull request already exist. This spec adds
**milestones**: a closed set of structured progress signals taken from real sources
(git state, executor output, the Gitea commit-status API), carried by the existing
progress endpoint ([worker lifecycle](worker-lifecycle.spec.md) 3.12,
[live work](live-work.spec.md) 3.1), plus a dashboard indicator for a claimed task that
has gone quiet.

# 2. Non-Goals

- No new endpoint, table, or task state; no change to state semantics or to the lease
  rule (a progress post still renews the lease).
- No transcript or tool-call stream.
- No usage in milestones. A running executor's usage has its own relay file and
  endpoint ([task cost](task-cost.spec.md) 3.8), read with the same fenced reader.
- No milestone history table: the latest milestone is on the task row, the history is
  the `task.progress` events.
- No change to `argus-delegate`'s JSON report (the last stdout line).

# 3. Decisions Made

## 3.1 Kinds and data (closed set)

| `kind` | `data` |
| --- | --- |
| `commit_created` | `branch` (string), `sha` (7-40 hex) |
| `pr_opened` | `number` (int >= 1), `url` (`http(s)`, no userinfo, query or fragment) |
| `ci_running`, `ci_passed`, `ci_failed` | `sha` (7-40 hex) |
| `gate_failed` | `gate` (string, at most 200 characters) |
| `waiting_input` | none |
| `looping` | `tool` (tool name, 1-100 of `A-Za-z0-9_.:-`), `count` (int >= 1); written by the repeat guard hook, see 3.5 |
| `waiting` | `on` (`ci` or `review`), `ref` (string, at most 200 characters), `since` (ISO time); posted by the host for a pending `argus-task wait` ([task helpers](task-helpers.spec.md) 3.7) |

Any other kind, or `data` that does not match its kind, is `422 validation_failed`.
`data` without `kind` is refused. Unknown keys are refused.

## 3.2 API

- `ProgressRequest` gains optional `kind` and `data`; `message` stays required (a
  readable line for clients that ignore milestones). MCP `report_progress` takes the
  same optional fields. The stored `progress_message` (and the `task.progress` event
  message) is always readable one-line text: a `message` that is a JSON object is
  rendered (`PR opened: #7 <url>` for `pr_opened`, else `<kind>: key value, ...`);
  any other message is stored as sent.
- `tasks.progress_kind` and `tasks.progress_data` (JSON text) are nullable. The task
  views expose `progress_kind` and `progress_data` (an object). The server adds `at`
  (its own time of the milestone) to `progress_data`, because later free-text notes
  move `progress_at`.
- A note **with** a kind sets the milestone, the message and `progress_at`. A note
  **without** a kind leaves the milestone as it is, so a PR link outlives chatter.
  Both are cleared where progress is cleared (retry).
- `progress_percent` is the last reported overall progress. A post without `percent`
  leaves it unchanged, so a milestone does not erase an earlier note's percentage; a
  later post with `percent` replaces it. The paths that reset a task's progress
  (release, expiry, retry, quota/runtime pause) also clear it.
- **Rate limit.** Free-text notes keep one per 10 s per task. A milestone is not
  limited when its kind differs from the stored `progress_kind`; the same kind again
  within 10 s is `429` like a note. A free-text note after a milestone is limited
  against `progress_at` as before.
- Old tasks have null kind and render as before.

## 3.3 Emitter (`argus-delegate`)

- A small pure module (`milestones.mjs`) with injectable probes (git, pull-request
  discovery, CI status). `argus-delegate` polls it every 15 s while the executor runs
  and once more when it exits.
- Sources: `HEAD` of `--cwd` differing from `HEAD` at start -> `commit_created`; an
  `http(s)` pull-request URL in the executor's output whose path is `/pulls/N`, once the
  forge shows that pull request has its head on the task's branch (`HEAD`'s branch in
  `--cwd`) and was created at or after the executor started -> `pr_opened`. A URL in
  output is only a candidate: executors print links to PRs they merely read. The
  emitter reads the PR through the same credential-free gateway client; without it, or
  when the read fails or returns nothing, nothing is emitted (`argus-task deliver`
  prints the authoritative URL). A definite rejection is remembered per URL; a failed
  read is retried on the next poll. The commit-status API for the current `HEAD` through the credential-free
  gateway client (`gitea-api.mjs`), when `ARGUS_REPOSITORY_URL` is allowlisted ->
  `ci_running` (pending), `ci_passed` (success), `ci_failed` (failure, error), the
  last also naming each failing status context as `gate_failed`; `waiting_input` when
  the executor's final JSON reports permission denials. Each distinct milestone is
  emitted once. A probe that throws is ignored for that poll.
- Sinks: one JSON line on stderr and in `<out>/milestones.jsonl`; one JSON line in the
  **relay file**; and a `POST /api/tasks/{id}/progress` when `ARGUS_API_URL`,
  `ARGUS_TASK_ID`, `ARGUS_TASK_ATTEMPT` and `ARGUS_AGENT_TOKEN` are all set. The container
  does not hold the token today, so the relay file is the path that works. The token is
  never logged or written to any file.
- **Relay file.** `argus-milestones.jsonl` in the directory of `ARGUS_MODEL_POLICY_FILE`
  (override: `ARGUS_MILESTONE_RELAY_FILE`), appended by `milestones.mjs`, capped at 256
  KiB. One line per milestone: `{v: 1, task_id, attempt, run_key, kind, data, message,
  at}`; no token, no network. `waiting_input` is not written.
- **Host relay** (`argus-milestone-relay.ts`, in the NanoClaw channel, started after the
  executor preflight and stopped with the attempt, with a bounded final drain). It reads
  the file with the shared fenced reader (`argus-fenced-relay.ts`): a symlink or
  non-regular file stops the relay; at most 256 KiB are read per poll; a partial last
  line waits for its newline; a line over 8 KiB is dropped; a shrunk or replaced file is
  read again from the top. Every record is checked against what the host knows: task and
  attempt equal the claim (other tasks are ignored), `run_key` is `r1:<task id>:...`, the
  kind is one of `commit_created`, `pr_opened`, `ci_running`, `ci_passed`, `ci_failed`,
  `gate_failed`, `looping` (never `waiting` or `waiting_input`), `data` has exactly the keys of 3.1,
  a SHA is 40 lowercase hex, a pull request belongs to the task's repository, and nothing
  credential-like is posted. The host builds the message itself. A rejected record is
  dropped with a reason code in the log. Valid records go to `POST
  /api/tasks/{id}/progress` with the host's token, once per (task, attempt, kind, data)
  from a bounded seen set, so a replayed file and the channel's own `pr_opened` do not
  post twice. A network error, `408`, `425`, `429` and `5xx` back off (2-30 s) and keep
  the record; `401` or `409` `stale_attempt`, `not_assignee`, `not_claimed` stop the
  relay; any other `4xx` drops that record. The pending queue holds 200 records.
- **`pr_opened` is verified by the API.** `POST /api/tasks/{id}/progress` with a
  `pr_opened` reads the named PR from the forge, outside the write, when the project has
  a configured repository. The PR must be open or merged (not closed), sit on the task's
  branch (or at a head the task pushed), and not predate the task. If it is not the
  task's, the call still succeeds and renews the lease, but records a
  `progress.pr_rejected` event (`attempt`, `reason`, `data`) and stores neither the
  milestone nor a PR artifact. A PR the forge cannot show, one of another repository, and
  any PR of a project with no repository configured are recorded as before (an outage
  must not drop a real PR). The NanoClaw channel relays a PR URL once per attempt and
  cannot tell such a rejection from a recorded milestone, so when a COMPLETE is refused
  `deliverable_missing` it forgets the URLs it relayed: the next reply naming the PR
  posts `pr_opened` again and Argus verifies it again.
- `ci_failed` for a head SHA is followed by one `gate_failed` per failing status
  context of that same SHA.
- Where a provider gives no signal (no repository allowlist, no commit status), the
  emitter writes no `ci_*` milestone; it never invents one. All executors (`claude`,
  `codex`, `opencode`, `agent`, `copilot`) share this path.
- Failures of a sink never fail the delegation.
- In every execution mode the NanoClaw channel also emits `pr_opened` itself.
  A PR URL of the task's repository, named in a reply, is posted once per attempt
  before handling the reply, and a claim-lost answer abandons the attempt. Host,
  owner and repository compare case-insensitively here and in the emitter's
  `ARGUS_REPOSITORY_URL` filter: the claim's URL is Argus's lowercase one, while the
  forge prints the owner's own casing (`2Mundos`).
  This covers the [single-layer experiment](single-layer-experiment.spec.md) 3.3.

## 3.4 Dashboard

- A task card and the activity header show the milestone label, short SHA, the PR as a
  link when present, and its relative time (`progress_data.at`).
- The task card and activity header also show overall progress as a small pie with its
  percentage whenever `progress_percent` is set. It is separate from the note and the
  milestone, so a milestone does not hide it, and it persists until a later post
  reports a new percentage. A succeeded task card always shows 100% as a checkmark,
  whatever percentage was last reported.
- Workers are asked to send a rough percentage with progress when they can: the MCP
  `report_progress` description and the NanoClaw reply instructions both say so. The
  channel reads a leading `NN%` in a plain progress reply as its `percent`
  ([task continuation](task-continuation.spec.md) 3.8).
- **No signal.** For a `claimed` task, when now minus `progress_at` exceeds
  `NO_SIGNAL_MINUTES` (default 10, overridable with `VITE_NO_SIGNAL_MINUTES`), the card
  says "no signal for N min" and the stale note is shown as the last known one, not as
  current. A claimed task that never sent progress has no `progress_at` and shows
  nothing extra.
- Tasks without a kind render as before.

## 3.5 `looping` (advisory evidence only)

- **Source.** The Claude `PostToolUse` repeat guard
  ([repeat-call reminder](../drafts/2026-11-04.repeat-call-reminder.draft.md))
  appends one `looping` line to the relay file when the same tool call is made 8 times
  in a row. `argus-delegate` gives the Claude process `ARGUS_TASK_ID`, `ARGUS_ATTEMPT`,
  `ARGUS_RUN_KEY` and `ARGUS_MILESTONE_RELAY_FILE`; without any of them the hook writes
  nothing. The payload is the kind, the tool name and the count, plus the task, attempt
  and run key. Nothing free-form: no arguments, no output, no note field. The host
  builds the message.
- **Bounds.** The hook ignores stdin over 1,000,000 characters, skips the append when the
  relay file would pass 256 KiB (the delegate's `MILESTONE_RELAY_MAX_BYTES`), and has a
  10 s timeout in the managed settings.
- **It is evidence, not a decision.** A `looping` milestone may not change task state,
  a gate, a lease or a merge, and no automation may act on it. An operator who reads it
  must check the tool calls themselves before acting.
- **Forgery path.** The relay file writer is unauthenticated: any process in the
  container can append a line, and the model can append a `looping` line with `Bash`
  (or suppress the real one). The host's checks (3.3) bound the shape of a record, not
  its truth. Treat the line as a claim by the worker, not as a measurement.

# 4. Open Questions

- Closed: the agent container needs no `ARGUS_AGENT_TOKEN`; the host relays the relay file
  (3.3).
- `ci_*` needs the repository to be allowlisted for the worker and a CI that posts
  commit statuses.

Model executions and selections publish `task.model_execution` and
`task.model_selection` events ([model observability](model-observability.spec.md)).

# 5. Constraints

- Single-node: no new service. The emitter reads local git and calls the Gitea API only
  through the gateway client.
- Never log or store credentials. PR URLs are sanitised before they are emitted.
- Migration `0019` is additive and nullable.

# 6. Implementation Consequences

One PR: this spec and its index link; migration `0019`, API, MCP and core model;
`milestones.mjs` and its wiring in `argus-delegate`; dashboard card and activity; tests
for each; regenerated `openapi.json` and `schema.d.ts`.

## Verification boundary

- Commands:
  - `uv run pytest -q -p no:cacheprovider apps/api/tests/test_kinds_progress.py`
  - `pnpm --dir apps/dashboard test` (includes `milestones.test.tsx`)
  - `node --test integrations/nanoclaw/engines/milestones.test.mjs`
  - `make test` runs the whole Python and Node suite.
- Verified: unit and fake-API level only: the milestone API and model against an in-memory database, `milestones.mjs` through `node --test`, and the dashboard card and activity in jsdom tests.
- Deterministic protocol evidence for `looping`: `tests/test_repeat_guard.py` runs the real hook and checks one record with the right identity; `argus-milestone-relay.test.ts` feeds it to the relay (one post at 8; stale, later-attempt, other-task, wrong-run-key and malformed lines post nothing). This is not proof of what a model sees; see the repeat-call draft.
- Not verified: milestones reported by a real worker through `argus-delegate` on a real harness CLI; the NanoClaw relay (`argus-milestone-relay.ts`), whose vitest suite runs only through `integrations/nanoclaw/provision.sh check` against a NanoClaw checkout; the dashboard in a real browser; production.
