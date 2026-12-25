---
status: implemented
created: 2026-11-01
updated: 2026-12-25
---

# Task deliverable

# 1. Purpose and Scope

A task says what to do (`spec`) and how to tell (`acceptance`), but not what it
must **leave behind**. A worker that ends with a summary and no pull request, or a
PR that was never green, still completes; Argus found out only if someone looked.
And a task could be created that can never deliver what it implies (a PR task with
no repository capability or no repository for its project).

A task gets one **deliverable**: the kind of result that counts as done. It is
validated twice: at **creation**, so a task that cannot reach its deliverable is
refused up front, and at **closure**, so a task is not completed or accepted
without the evidence its deliverable needs.

In scope: the enum and its storage, the creation rules, the completion gate, the
accept gate for results that depend on the forge, editing, binding a pull request
the worker opened but never reported, taking a task that failed for want of that PR
to review once the PR merged, and every entry point that creates, edits or closes
a task.

# 2. Non-Goals

- **One deliverable per task.** No lists, no combinations (a task may still write
  knowledge or open a PR beyond its deliverable; only the deliverable is checked).
- **No auto-close.** Argus never polls the forge to accept a task. A `pr_green` or
  `pr_merged` task (except `pr_merged` under `delivery.auto_merge`, 3.4) waits for an orchestrator or human, as any reviewed task does
  ([delivery](task-delivery.spec.md) 3.4: merged is not accepted by itself). The
  delivery reconciliation (3.8) is an explicit manager request and ends in
  `in_review`, never in `succeeded`.
- **No forge writes** and no forge calls inside a write transaction.
- **No judgement of quality.** The deliverable proves something exists, not that it
  is good; that stays with `acceptance`, `review` and independent review.
- **No kind default** in this version; the default is `response` unless a
  [task default](task-defaults.spec.md) setting names another.
- **No deployment, issue or release values.** They depend on grants and systems
  Argus does not read.
- No migration of existing tasks beyond the column default (3.2).

# 3. Decisions Made

## 3.1 Values and their evidence

`Deliverable` (`argus_core.tasks`). The default is `response`.

| Value | Counts as done when | Needs at creation |
| --- | --- | --- |
| `response` | the result has a non-empty summary (the envelope already requires one) | nothing |
| `knowledge` | the completing agent published or proposed a knowledge page or revision since this attempt was claimed (a worker writes it with `argus-task knowledge write`, [task helpers 3.12](task-helpers.spec.md)) | nothing |
| `artifact` | the result lists at least one artifact of this task (a result that lists none gets the completing attempt's uploads, 3.4) | nothing |
| `subtasks` | the task has at least one child task that is not cancelled | nothing |
| `branch` | a branch artifact observed as pushed (state `open` or `merged`), or any open or merged PR artifact | `repository:write`, a project repository |
| `pr_open` | a PR artifact of the task that is open or merged (from the `pr_opened` milestone or an observation) | same |
| `pr_green` | `pr_open`, and the forge shows exact-head checks `success` (or the PR merged) | same |
| `pr_merged` | `pr_open`, and the forge shows the PR merged | same |

`branch` < `pr_open` < `pr_green` < `pr_merged` is a ladder: each level needs
the previous one's evidence. The first four are independent of it and of each
other.

## 3.2 Where it lives

`tasks.deliverable` (migration `0068`), `TEXT NOT NULL DEFAULT 'response'` with no
`CHECK`, so a new value needs no table rebuild; the API enum is the authority.
`TaskCreate.deliverable` (omitted: the [task default](task-defaults.spec.md), else `response`), `Task.deliverable`, the claimed
task, and the attempt definition snapshot ([task edit](task-edit.spec.md) 3.5)
carry it. Rows that predate the column read `response`, which is what they were
held to (a summary), so no existing task changes behaviour.

## 3.3 Creation rules

For `branch`, `pr_open`, `pr_green` and `pr_merged`, creation (and a draft publish,
a routine template save and an edit, which share the rules) is refused with
`422` when:

- `repository:write` is not among the task's required capabilities, after the
  kind's and the [task defaults](task-defaults.spec.md): `deliverable_capability`;
- the task's project has no proven repository (the pools' `nanoclaw.repositories`
  map, [delivery](task-delivery.spec.md) 3.1): `deliverable_repository`.

Each error names the deliverable and what is missing, and the setting a value came
from when a task default supplied it (task defaults 3.5). The capability is not
added for the caller, and a default deliverable is not merge authorization. Orchestrators still get an automatic read checkout for configured
projects without setting any capability ([project code
availability](project-code-availability.spec.md)); branch/pr deliverables still
require `repository:write` here. `pr_merged` does not require `delivery.allow_merge`:
a human or orchestrator may merge; the worker's prompt states whether it may (the
task input grants it, or `delivery.auto_merge` does, 3.4).

## 3.3.1 Explicit task merge denial

An owner or authorized orchestrator authors `input.delivery.deny_merge: true`
(boolean) through REST task creation, MCP `create_task`'s `input`, a REST/MCP task
draft body, or a routine task template. The stored input, immutable task origin
(`created_by`, `prompt_trust`), and attempt definition snapshot are the audit
record. Only non-worker origin input is authoritative. No prose is parsed and
historical tasks are not migrated. Omitted denial, `deny_merge: false`, and legacy
`allow_merge: false` preserve existing behavior.

Explicit denial vetoes both global/project `delivery.auto_merge` with `pr_merged`
and `allow_merge: true`; conflicts resolve to denial. The task read's merge
decision exposes `deny_merge`, reports no grant, and the effective worker contract
and trusted guidance name the denial. The channel never issues a merge token for
it, clears inherited grants, and the normal merge helper refuses the denial before
any forge request, even if grant environment flags are also present. Environment
flags are never an owner authoring surface. Existing CI, exact-head review,
repository identity and write-capability gates remain required for allowed tasks.
All engines use the same channel policy and helper.

**G7 regression and containment.** A prose instruction or legacy false grant can
coexist with auto-merge and therefore cannot express an enforced veto. When a task
is authorized only by `delivery.auto_merge`, the worker contract still states that
merging is authorized rather than required and instructs the worker to follow a task
instruction that reserves the merge for a human or orchestrator; however, that
prose precedence is guidance to the worker rather than an enforced veto. The
enforced per-task veto remains `input.delivery.deny_merge: true` (which blocks the
merge token and `argus-task merge` helper regardless of project or global
auto-merge). Operators must author the structured denial before publishing; use
`pr_green` when the worker should stop after green CI, or retain `pr_merged` when an
owner will merge.
Inspect the task input and merge decision before dispatch. Input is immutable on
published tasks: for an existing running task, stop/cancel its attempt through the
supported lifecycle, confirm the worker stopped, and create a replacement with the
denial (or correct an unpublished draft). Disabling project auto-merge is additional
containment, but does not revoke an explicit allow grant. Steers and worker shell
flags do not change authority. This is a supported-helper policy boundary, not
sandbox protection against a worker rewriting helper code or fabricating a complete
HMAC tuple: the existing shared environment is not a secrecy boundary.

## 3.4 Completion gate

`complete` checks the evidence of 3.1 that Argus holds inside the transaction.
Missing evidence is `422 deliverable_missing` with `details` naming what to do
(for example "open a pull request, then report `pr_opened`"). Nothing is
recorded and the worker keeps its claim, so it can fix the gap in the same
attempt; if it cannot, it fails or blocks as before. The gate runs before
the checklist and review steps.

**Listed artifacts.** A completion whose result lists no artifact gets every
artifact the worker uploaded in the completing attempt, for every task and
whatever the transport. The native worker's final reply carries no ids, so this is
how `argus-task attach` counts. A result that names ids keeps exactly those. The
host's `stderr-tail` diagnostic and orchestrator attachments are never added. An
artifact of an earlier attempt is not added either: it counts only when the result
names its id, so a native worker on a new attempt attaches the report again.

**Held PR.** With `review.before_pr` on and independent review required
([settings](settings.spec.md) 3.14), a `pr_green` or `pr_merged` completion with no PR
artifact passes the gate when `result.data.head_sha` is the full pushed head: Argus
opens the PR after the approval. Without that head it is `deliverable_missing`.

The NanoClaw channel returns `deliverable_missing` to the worker in the same
attempt, keeping its claim, so the worker can report the missing evidence and
complete again. It never turns this correctable refusal into a `channel_error`
failure. An existing or merged PR must be reported, not replaced with a new PR.
In every execution mode the channel records a PR URL of exactly the task's
repository named in a reply as `pr_opened` before forwarding the completion
([progress milestones](progress-milestones.spec.md) 3.3).

**Automatic binding (PR levels).** A worker can open a PR through the forge
gateway with no way to write `pr_opened` itself. So before refusing a `pr_open`,
`pr_green` or `pr_merged` completion that has no PR artifact, Argus makes one
binding attempt from what it holds. The caller (`complete_task`) does it before
the write, with `PrChecker`, never inside the transaction (`pr_binding.find_pr`),
and hands the result to `complete`. It runs only for the current assignee, and
never when the task already holds a PR artifact: an explicit worker report comes
first and the forge is not read.

- **Candidates.** One forge list: the pull requests of the project's repository
  (3.3), any state (open, merged and closed), newest created first (`sort=created`,
  `direction=desc` on GitHub, `sort=newest` on Gitea), read with the repository's own
  credential in pages of 50 (`per_page` on GitHub, `limit` on Gitea) until a page is
  short or reaches a PR created before the task. The task's PR is newer than the
  task, so it is found, open or merged, however many other PRs are newer. Argus
  filters the list itself; text the worker wrote never nominates a PR, so a worker
  that does not name its PR is found too. No other forge read is made. A list that
  cannot be read in full (no credential, an error
  status, a body that is not a list, or 10 full pages without reaching the task's
  creation) binds nothing and the advice says the search could not be completed.
  Repository identities compare case-insensitively everywhere (Argus stores them
  lowercase); the NanoClaw channel and the delegate's milestone tracker match a PR
  URL in the owner's own casing (`2Mundos`) to the claim's lowercase repository.
- **Attributable.** A candidate counts when it is readable (not `unknown`, with a
  head), not `closed`, and either its head branch is the task's branch
  (`argus/task-<first 8 characters of the task id>`) or its head is a commit the
  task pushed (continuation commit and branch artifacts, `wip`). When the task
  pushed commits, the PR head must be one of them, so a moved head is refused as in
  3.7. Another task's branch never counts.
- **Exactly one.** One match is bound. None, or more than one, is not guessed: the
  completion is refused as above, and the advice adds what was searched (the
  repository, the branch and pushed heads) and what was found (how many PRs
  were read, and each PR on the branch or at a pushed head with why it did not
  count). It carries refs and
  counts only, never a credential.
- **Recorded as host-derived.** The PR artifact has provenance `argus_event`, not
  `worker_reported`, and the event `task.pr_reconciled` (the one 3.7 writes) carries
  `source: "completion"`, so an audit tells the two apart. A later explicit report
  of the same PR that adds no state or head, or an explicit `reconcile-pr` of the
  same PR and head, is a no-op. Replays find the artifact and change nothing.
- **Evidence only.** The bind waives nothing: the PR state and checks still decide
  the closure gate (3.5), and a bound `pr_green` or `pr_merged` goes to
  `in_review` with `deliverable_pending` like a reported one.

**Auto-merge.** When the effective `delivery.auto_merge`
([settings](settings.spec.md) 3.10) is on for the task's project, a `pr_merged`
task is **authorized** to merge itself (and is not required to merge by the
setting alone). Both NanoClaw and native worker contracts tell a worker authorized
only by `delivery.auto_merge` (`<source>`) that merge is authorized, not required,
that the task is accepted only once the forge shows the PR merged, and that if the
task's own instructions say the worker must not merge (a human or orchestrator
merges), the worker follows that instruction even under auto-merge: it opens the
PR, gets CI green and reports, and waits. That task-instruction precedence is
guidance to the worker, not an enforced veto; the enforced per-task veto remains
`input.delivery.deny_merge: true` (3.3.1), and the merge token and `argus-task
merge` helper remain gated only by the enforced authorization. When
`review.independent` is `off`, completion still needs the PR merged: `complete_task`
reads the task's PR (the reported one, or the one the binding above found) with
`PrChecker` before the write, never inside it, and `complete` accepts only when
the forge shows it `merged`. An open, closed or unreadable PR is `422
deliverable_missing` naming the state and telling the worker to merge it, so the
worker keeps its claim and can merge and complete again; unconfirmed is never
success. When `review.independent` is enabled, completion does not require a merge
before review ([pre-merge independent review](pre-merge-independent-review.spec.md)):
an open PR whose exact-head checks are `success` (or an already merged PR) passes
completion and enters `in_review` for independent review before any merge is
authorized; closure still requires the forge to confirm `merged` at the exact
reviewed PR and head. A merged PR completes straight to the task's normal outcome
(`succeeded`, or `in_review` for its own `review`, an open checklist item, a task
with no structured acceptance that already holds a PR, or independent review),
with no `deliverable_pending`. A PR that merged before the worker reported it
counts. The setting is read at completion, so turning it off lets the next
completion take the pending path below.

The task read states whether this task's merge is authorized (`merge`, with the
deliverable, the effective auto-merge and its source, and `allow_merge`); see
[worker lifecycle](worker-lifecycle.spec.md) 3.7. It is the decision the merge helper
applies, from the same cases, not a hint.

**Acceptance off.** With `review.acceptance` off ([settings](settings.spec.md) 3.11)
no completion waits in review, so a `pr_green` or `pr_merged` task gets the same
completion-time forge read as auto-merge: `merged` passes either level, `pr_green`
also passes with an open PR whose head checks are `success`; anything else, or a PR
the forge cannot confirm, is `422 deliverable_missing` and the worker keeps its
claim. A PR found by the binding search carries no check read, so for `pr_green` it
passes only merged; a worker that reports its PR gets the full read. The task's
`review` mode and open checklist items do not hold it.

`pr_green` and `pr_merged` depend on facts that change after the worker is done.
A completion with an open PR artifact for either goes to `in_review` (a review
decision for the orchestrator is opened even when `review` is `none`) with
`deliverable_pending` in the event, and never to `succeeded`.

### 3.4.1 Evidenced no-op

A `pr_open`, `pr_green` or `pr_merged` task whose correct result is "nothing to
change" (a routine audit that finds the repository clean, or one whose only fixes need
an owner decision) can complete without a PR only when it opts in: `allow_noop` (task field, default false; a routine template
may set it, [routines](routines.spec.md) 3.1). Without it nothing changes.

The completion carries `result.data = {"outcome": "noop", "reason": "...",
"evidence": ["...", ...]}`: a non-empty `reason` and 1 to 20 non-empty `evidence`
strings (the command and what it showed). A plain summary is not enough: an invalid
marker is `422 deliverable_missing` naming what is missing, and on an opted-in task
the refusal of a completion with no marker states the form. A no-op must not hide
work, so it is `422 noop_refused` when the task holds a PR (reported or found by the
binding search), a reported branch artifact or recorded WIP, when the forge shows
the task branch (`argus/task-<first 8 characters of the task id>`) at a head other
than its base's, or when that cannot be read (fail closed). `complete_task` reads the
branch and the default branch before the write, only for such a completion.

An accepted no-op skips the PR and forge checks above, ends the task `succeeded`
(open checklist items still send it to review, as any completion) with
`delivery_outcome: noop` on the task, and records `task.noop_completed` with the
reason and evidence. It binds no PR, so delivery work and merge are never reached, and
independent review is skipped (`no_delivery`) even when its text cites another task's
PR or commit. `data.findings` of a routine run is filed as for any succeeded run
([routines](routines.spec.md) 3.3), with the same human approval.

**Worker side.** The native prompt of an opted-in PR task states the exception and the
exact JSON; a task that did not opt in is not told of it. Argus cannot see work that
was never pushed or reported, so before sending a no-op the native worker checks the
checkout with git inside the task container: uncommitted or untracked files
(`.argus-delegate/` aside) or commits on no remote branch hold the no-op back, as does
a check that cannot run. The session is told to deliver or discard the work, at most
twice, and then the task fails. `noop_refused` is returned to the session in the same
attempt like `deliverable_missing`, within the same bound.

## 3.5 Closure gate

Accepting a review decision for a `pr_green` or `pr_merged` task reads the forge
first, **outside** the write transaction (`PrChecker`, as for the delivery
projection), and passes the result in:

- `pr_merged`: the PR must be `merged`.
- `pr_green`: the PR must be `merged`, or `open` with `checks_combined` `success`.
- A PR the forge cannot confirm (no PR found, `unknown` state, unread checks) is
  `409 deliverable_unverified`; a PR that is known but short of the level is
  `409 deliverable_unmet`. Both name the PR state and checks. Argus never
  invents success.
- Rejecting is never gated. An accept that reached the service without a forge
  read is refused as `deliverable_unverified` (fail closed).

The gate applies to every route that answers a decision (single and batch;
the MCP and inbox actions use them). **Independent review** never accepts such a
task on the reviewer's word: on approval it opens the review decision, which then
passes the gate above. The one exception is a task with `review=none` and acceptance
off, which has no manual review to ask for: the approval accepts it only after the
same gate passes on a forge read made before the write, on the reviewed head;
otherwise it waits `awaiting_forge` and is rechecked (settings spec 3.5).

### Issue linkage

When a task names a tracker issue (`#<n>` in its title, spec or acceptance), the
worker briefing requires a standalone `Closes #<n>` line in the PR body. Gitea
and GitHub close an issue on merge only for that form; prose such as "reported
in #1345" links and closes nothing. At COMPLETE the nanoclaw channel checks a PR
body the worker reports as `data.pr_body` (no network call; Argus holds no PR
body) and, when the line is missing, sends a non-fatal advisory naming the
issue. The completion is never rejected for it.

`delivery.pr_body_refs_only` ([settings](settings.spec.md) 3.17) overrides this rule: when
it is on, the briefing asks for `Refs #<n>` instead, the advisory becomes a notice about a
closing keyword in the reported body, and the human closes the issue.

## 3.6 Editing

`deliverable` is editable where the capabilities are (ready-like states) and
in `in_review`, where a deliverable that turned out to be unreachable (for
example `pr_green` on a repository without CI) can be lowered. The creation
rules of 3.3 run on the resulting capabilities and deliverable, so removing
`repository:write` from a PR task is refused too. The edit is audited as any other
([task edit](task-edit.spec.md) 3.7).

## 3.7 Binding an unreported pull request

A worker can open a PR and end without reporting `pr_opened` (task `cdd08585`
failed `deliverable_missing` while its PR was open, and the PR later merged). The
completion gate binds such a PR itself when it is unambiguously the attempt's
(3.4); this explicit request covers the rest.
`POST /api/tasks/{id}/reconcile-pr` (orchestrator or admin) binds such a PR to
the task as its PR artifact, given `repository` (`https://host/owner/repo`),
`number`, the exact 40-character lowercase `head_sha` and a `reason`.

- **Checks before any write.** The repository must be the one the task's project
  proves (3.3; none is `422 deliverable_repository`, another is `422
  pr_wrong_repository`), checked before a credential is used. The PR is then read
  with `PrChecker`, outside any write transaction. A PR the forge cannot confirm
  (not found, unreadable, no head) is `409 pr_unverified`; a head other than
  `head_sha` is `409 pr_stale_head`, naming the forge head. Nothing is guessed.
- **One write.** In one transaction, at `tx.now`: a PR continuation artifact
  (`ref` the number, `url`, `head_sha`, `state` open, merged or closed as read,
  provenance `orchestrator`), and the event `task.pr_reconciled` with the actor,
  reason, repository, number, URL, head, PR state, task state and contract
  revision.
- **Identity.** A PR is bound to one head at a time. Repeating the same repository,
  number and head returns the task and writes nothing (no forge read); another
  head for a bound PR is `409 pr_already_bound`.
- **Advancing the head.** A verified advance names the head the caller saw bound
  as `expected_head_sha`: the forge must show the new `head_sha` (`409
  pr_stale_head`), the base must be unchanged (`409 pr_base_changed`), and the
  bound head must still be `expected_head_sha` (`409 pr_stale_binding`, also when
  nothing is bound). It is compare-and-set, re-checked in the write; each advance
  adds a `task.pr_reconciled` event with `previous_head_sha`, so the history is
  kept. Only an orchestrator or admin may do it.
- **Follow-up of an earlier task.** A task that updates a PR an earlier task
  delivered (the PR predates it) is bound with `follow_up_of`, the earlier task's
  id. Argus requires that task to be another task of the same project that holds
  this PR as its own artifact and was created no later than the PR (`422
  follow_up_original`), records `follow_up_of` and the PR's base in the event, and
  never changes the relationship afterwards. The delivery read and the completion
  gate share one resolver (`delivery.follow_up_bound`): a PR that predates the
  task counts only for such a binding, while the forge still shows the bound head
  and base and the original still holds the PR. A merge before the task, prose, a
  worker's report and an unrelated binding are still refused, and review, CI and
  the closure gate are unchanged.
- **Evidence only.** The binding changes no state, attempt, failure count,
  decision or checklist item, and waives no gate. It supplies the PR artifact the
  completion gate (3.4) looks for; `pr_green` and `pr_merged` still pass the
  closure gate (3.5) against the forge, and open checklist items still send a
  completion to review.
- **Read back.** The gate and the delivery read treat a PR bound here as the
  task's even when the forge shows it on another task's branch (a sibling's
  branch), as long as the forge head is still the bound head; a moved head, a PR
  that predates the task (except a declared follow-up), or an unbound PR on another branch is still refused. A
  squash-merged PR (`closed`, `merged=true`) reads as merged.

What that means per state:

- `failed`, `cancelled`, `succeeded` stay as they are: a binding never resurrects
  a task. A failed task (the `deliverable_missing` case) moves on through the
  operator `retry`, whose next attempt's contract carries the bound PR (phase
  `qa` when merged, `resume` when open), or, once the bound PR merged, through
  the delivery reconciliation (3.8), which opens the review without a rerun.
- `claimed`: the holder's next `complete` sees the artifact.
- `in_review` (including `deliverable_pending`): the bound PR is the newest PR
  artifact, so the accept reads it.
- Other states: recorded; the next claim sees it.

There is no unbind: the binding is a forge-verified fact and the event is the
audit record. A wrong PR cannot pass the checks; a PR that later changes is
reported by observations, and an accept still reads the forge.

## 3.8 Reconciling a merged delivery

The binding records the evidence but moves nothing, so a task that failed
`deliverable_missing` whose PR later merged (task `1a7c140b`, PR #154) showed the
delivery `merged`, `accept_blocked` `not_in_review`, a pending checklist and no
decision: the only way on was a `retry` that reruns a worker to verify a merge.
`POST /api/tasks/{id}/reconcile-delivery` (orchestrator or admin; a worker is
`403`) moves such a task from `failed` to `in_review` and nothing else. The body
is the binding's (`repository`, `number`, exact `head_sha`, `reason`) plus the
failure the caller looked at: the task's `attempt` and the `failure_event_id` of
its latest event into `failed`.

- **Eligibility** (Argus's own facts, checked before the forge read and again in
  the write): the repository passes 3.7's check (`422`); the task is `failed`
  (else `409 task_not_failed`, so `succeeded`, `cancelled` and live states are
  untouched); the named attempt and failure event are the current ones (else `409
  stale_failure`); that failure is `deliverable_missing`, meaning a `channel_error`
  fail whose error carries the channel's fixed refusal text `(422
  deliverable_missing)` ([failure classes](failure-classes.spec.md) 3.1; any other
  failure is `409 failure_not_deliverable_missing`); the PR is bound (3.7) at
  `head_sha` (else `409 pr_not_bound`, or `409 pr_stale_head` when it is bound to
  another head); and the task holds no other PR artifact (`409 pr_ambiguous`), so
  the accept reads the same PR. A summary, note or progress text that names a
  merged PR is not evidence: only the binding is.
- **Forge** (read with `PrChecker`, outside any write transaction): the PR must be
  `merged` at exactly `head_sha` with a merge commit. Unreadable, not found, or no
  merge commit is `409 pr_unverified`; another head is `409 pr_stale_head`; open
  or closed unmerged is `409 pr_not_merged`.
- **One write.** In one transaction the checks above run again; when the task
  recorded a branch (`commit_created`), the PR's head branch must be one of them
  (`409 pr_branch_mismatch`). The task goes to `in_review` (`archived_at` and
  `retry_at` cleared, as `retry` does) and the normal review decision opens
  (audience human when `review` is `human`, else orchestrator). The event
  `task.delivery_reconciled` records the actor, reason, `from`/`to`, attempt,
  failure count, decision, failure event and reason, failure class, repository,
  number, URL, head, head branch, merge commit, merge time and contract revision.
- **What stays.** Attempt, failure count, error, attempt records, every earlier
  event and the checklist are unchanged. No attempt starts, no retry is
  scheduled, no other task is written. The review decision is the gate: merge and
  green checks accept nothing, the delivery still shows `accept_blocked`
  `checklist_pending` while items are open, and the accept passes 3.5 against the
  forge. Rejecting returns the task to ready as any rejected review does.
- **Idempotence.** The same failure, PR and head again returns the task and
  writes nothing (no forge read); another PR or head for an already reconciled
  failure is `409 delivery_already_reconciled`. Concurrent requests serialize on
  the writer: the first moves the task, the rest replay.

### Operator runbook

1. **Verify on the forge** by hand: the PR is merged, its head commit is the
   task's work (the branch from `commit_created`, the diff matches the spec), and
   it is the only PR for the task. Note the full 40-character head SHA.
2. **Read the failure**: `get_task` gives `attempt`; the task's events give the
   latest one with `to` `failed`, whose `reason` is `channel_error` and whose
   error contains `(422 deliverable_missing)`. Anything else is not this path:
   use `retry`, or leave the task failed.
3. **Bind**: `reconcile_task_pr` (`POST .../reconcile-pr`) with the repository,
   number, head and a reason. `get_task_delivery` now shows the PR.
4. **Reconcile**: `reconcile_task_delivery` (`POST .../reconcile-delivery`) with
   the same PR and head, the attempt, the failure event id and a reason that says
   what you verified.
5. **Review**: check the acceptance items against the merged code, then answer
   the review decision. Accept only when the checklist holds; reject sends the
   task back to ready for a new attempt.

What not to do: do not `retry` a task only to have a worker restate a merge; do
not edit the database or force a state; do not bind a PR you have not read on the
forge. There is no undo of the reconciliation: if it was wrong, reject the review
decision (the task returns to ready) or cancel the task; the event stays as the
audit record.

## 3.9 Entry points and engines

- **REST**: `deliverable` on `POST /api/tasks`, the task read and `PATCH`; the
  decision answer routes enforce 3.5; `POST /api/tasks/{id}/reconcile-pr` (3.7)
  and `POST /api/tasks/{id}/reconcile-delivery` (3.8). **MCP**: `create_task` and
  `edit_task` take it, `get_task` returns it; `answer_decision` goes through the
  same routes; `reconcile_task_pr` and `reconcile_task_delivery` call the same
  service functions as the routes. **Dashboard**: a select in the new-task form
  and the edit form, and a line in the task facts; the binding and the
  reconciliation are orchestrator operations with no dashboard control (the
  reconciled task's review decision shows as any other). **Drafts and routines**
  use `TaskCreate`'s field.
- **Engines**: the gates are server-side and engine independent. The NanoClaw
  channel states the deliverable, and whether merging is allowed, in the trusted
  part of the prompt, so Claude, Codex, Cursor, Copilot, custom and local
  workers all see the same rule. A runtime that does not use the channel is
  still held to the completion gate. The binding (3.7) and the reconciliation
  (3.8) are server-side too and serve every engine's tasks alike; the
  historical `deliverable_missing` failure text comes from older NanoClaw
  channels, so a task of a runtime that does not use it is not eligible and is
  retried. Current channels return that refusal to the worker within its claim
  (3.4), for every engine.
- **Way back**: the deliverable can be edited (3.6); a refused completion
  leaves the claim open; a rejected review returns the task to ready; a failed
  task with a bound PR is retried (3.7) or, once merged, reconciled to review
  (3.8), whose decision can still reject.

## 3.10 Review disposition and accepted deviation

A task's success says how it was reviewed. `review_disposition` on the task
(`outcome`, `reason`, `unmet` item ids, `decided_by`, `decided_at`, `attempt`) is
set on every move to `succeeded`:

- `accepted`: a review decision (or independent review) accepted it with every
  acceptance item `done`.
- `accepted_with_deviation`: the owner accepted it over unmet items; `reason` is
  the answer text.
- `not_reviewed`: the task succeeded on completion without a review, for
  example `review.acceptance` off ([settings](settings.spec.md) 3.11, `reason`
  `acceptance_off`).
- `force_accepted`: the owner closed a non-terminal task with "Accept and
  close" (`POST /api/tasks/{id}/force-accept`, MCP `force_accept_task`); `reason`
  is the required owner text (see 3.10.1).

Unmet criteria never read as met. On every success, an acceptance item that is
not `done` is stored `verification_missing` (with the `unmet_at_success`
reason) and listed in `unmet`; nothing marks it `done`.

### 3.10.1 Force accept

A task stuck where the only exit is cancel (for example `in_review` when every
independent `code_review` child dies and the owner has already verified and merged
the PR) is ended as `succeeded` by the owner action `force-accept`, which keeps the
outcome instead of losing it as a cancel would.

- Body `{reason, expected_version?}`: `reason` is required (non-blank, at most
  2000 characters; `422` otherwise); a stale `expected_version` is `409
  stale_version`. Caller scope is that of cancel: manager or admin, orchestrator
  tokens included. MCP: `force_accept_task(task_id, reason, expected_version)`,
  owner-authorized only.
- Allowed from every non-terminal state. `succeeded`, `failed` and `cancelled`
  answer `409 task_not_open` and change nothing.
- One write: state `succeeded` with `review_disposition.outcome = force_accepted`
  (`reason`, `decided_by` the actor); an active claim ends like a release (the
  attempt outcome is `released`, no failure counted, the holder's next write is
  refused); open decisions are cancelled, not answered; non-terminal
  `code_review` and `review_verification` children are cancelled and no
  replacement reviewer is spawned; unmet acceptance items stay
  `verification_missing`; dependents are promoted as for any success.
- Event `task.force_accepted` carries `reason`, `forced_by`, `prior_state`
  and, when the task names a PR, `pr` (`url`, `state`, `head_sha`) as the
  delivery projection showed it just before the write (best effort).
- No deliverable evidence or review is required. Nothing is written to the forge:
  no merge, push or PR close. No setting changes and no other task's review gate
  is touched.

The review gate (`review=orchestrator` or `human`) has three choices, also on
decisions opened before this change:

- `accept` is `409 acceptance_unmet` (the unmet ids in `details`) while an
  acceptance item lacks evidence. The ways forward: evidence the items
  (`update_task_continuation`), `reject`, or the deviation below.
- `accept_with_deviation` succeeds anyway and needs the answer text (`422
  deviation_reason_required` when blank): what deviates and who authorized it.
  It is meant for an owner-authorized exception; Argus records it, it does not
  judge it. Delivery gates (3.5) still apply.
- `reject` is unchanged.

The decision preview reports the `acceptance_unmet` refusal and the items a
deviation would leave unmet. REST (`POST /api/decisions/{id}/answer` and the
batch route), MCP `answer_decision(s)`, inbox actions and the dashboard decision
form all use the same service path; the task read and the dashboard task facts
show the disposition. The way back from a deviation is a follow-up task: a
succeeded task is terminal.

# 4. Open Questions

- Should Argus close `pr_merged` tasks itself once the forge shows the merge, for a
  worker that is gone (an in-process loop)? `delivery.auto_merge` covers a worker
  that merges and completes in its attempt. Deferred: it needs persisted forge state
  ([delivery](task-delivery.spec.md) 4) and a policy on who may auto-close.
- `knowledge` evidence is the author's own write during the attempt. Linking a
  page to its task (a `task` source) would be exact, but the worker tools do not
  pass one yet.
- Should kinds carry a default deliverable (`code_review` is a `response`,
  an implementation kind a `pr_open`)?
- `pr_green` on a PR whose repository reports no checks stays unverified
  forever; lowering the deliverable (3.6) is the way out today.
- The `deliverable_missing` failure is recognized by the channel's fixed error
  text. A typed failure reason sent by the channel would be exact; it needs a
  channel change and a [failure classes](failure-classes.spec.md) row.

# 5. Constraints

- Single node, SQLite only; one added column.
- The forge is read only outside write transactions, within the delivery
  budgets; the gate uses no new credential path.
- All writes through `Database.write()` with `tx.now`.
- English only.

# 6. Implementation Consequences

- `argus_core.tasks`: `Deliverable`, `TaskCreate`, `Task`, `ClaimedTask`.
- `apps/api/src/argus_api/db/migrations/0068_task_deliverable.sql`.
- `apps/api/src/argus_api/tasks/deliverable.py`: creation rules, completion
  evidence, accept check. `service.create_task`, `check_create`, `complete`,
  `review`, `edit_task` and the attempt snapshot call it;
  `independent_review` opens a decision for forge-gated deliverables, except for a
  `review=none`, acceptance-off parent, which it settles from a forge read
  (settings spec 3.5; `review_settle` rechecks while it waits).
- `decisions`: the single and batch answer routes read the forge first and
  pass the result to `answer`.
- 3.10: `0078_task_review_disposition.sql` (one nullable JSON column),
  `argus_core.tasks.ReviewDisposition`, `argus_core.decisions.REVIEW_OPTIONS`,
  `service._apply` (`_settle_acceptance`), `service.review` (deviation),
  `check_acceptance_met`, the decision answer, preview and inbox effects, the
  dashboard task facts. Tests: the refused accept, the blank-reason refusal, the
  deviation's disposition and `verification_missing` items, acceptance off.
- `apps/api/src/argus_api/tasks/pr_binding.py`: the binding (3.7) and the
  delivery reconciliation (3.8), their routes and MCP `reconcile_task_pr` and
  `reconcile_task_delivery`; `argus_core.delivery.PrBinding` and
  `DeliveryReconciliation` are the requests; `service.review_failed` is the
  transition; `delivery.ForgeSnapshot.merge_sha` carries the merge commit.
- `argus_core.task_edit` (editable fields), MCP `create_task`/`edit_task`
  text, regenerated `openapi.json`/`schema.d.ts`, dashboard forms and facts,
  the NanoClaw prompt line, [task delivery](task-delivery.spec.md) and
  [task edit](task-edit.spec.md).
- Tests: creation rules per level (and drafts, routines, edit), the completion
  gate per level, the pending path, the accept gate (met, unmet, unverified,
  batch, independent review), the editable fields; the binding (success and
  audit event, replay, stale head, wrong repository, unreadable forge, terminal
  and pending states, no forge read while the write lock is held); the
  reconciliation (the incident fixture `1a7c140b`/#154 showing the gap, prose not
  being evidence, success with history and checklist unchanged and accept still
  gated, replay, concurrent requests, wrong repository, head, branch, stale
  failure, open PR, unverified forge, missing merge commit, a second PR, a worker
  caller, another failure, other states).

## Verification boundary

- Verified by tests: rule and gate behaviour with a fake forge transport.
- Not verified: a live forge, and real workers reporting the evidence the gate
  asks for.
