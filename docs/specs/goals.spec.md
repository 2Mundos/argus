---
status: implemented
created: 2026-12-21
updated: 2026-12-26
---

# Goals

# 1. Purpose and Scope

An operator can ask Argus to "finish the restore flow in the task archive
spec", leave, and return to see what works, what remains unproven and what
needs a decision. The goal belongs to a non-`global` project and survives
changes of conversation, worker and engine. A project spec usually defines
success. A short written objective with acceptance criteria works too.

Borrow the bounded continuation loop from
[Hermes persistent goals](https://github.com/NousResearch/hermes-agent/blob/main/website/docs/user-guide/features/goals.md).
In Argus one cycle assesses evidence across tasks and decides what to do
next. A worker can finish its assignment while the goal remains open.

# 2. Non-Goals

- No new task kind, worker loop, recurring schedule or cross-project roadmap.
  [Routines](routines.spec.md) own work that repeats on a clock.
- No goals on the `global` project (`422`, matching task creation).
- No requirement that projects use Argus's spec template. Only a regular repository task can change a project's source spec.
- No completion estimates based on task counts, time spent or model confidence.
- No separate whole-report approval state or cross-project goals page:
  per-criterion human-only sign-off covers final human approval, `human` goal
  decisions surface in Inbox, and the shell's
  [goal tray](live-work.spec.md#37-goal-tray) shows goals under way across
  projects.
- No deletion of goals or history; completed and cancelled goals stay viewable
  and can be filtered out of the default active list.

# 3. Decisions Made

## 3.1 Start from a spec or a request

**New goal** in a project's Goals tab opens the project's
[specs browser](project-specs.spec.md), which lists the repository's
Markdown files with cached frontmatter status, previews one pinned to its
commit, and creates a draft from its extracted criteria whose agent review
starts at once (3.1.2); the draft
form's typed repository path, optional section and desired outcome remain
as a fallback for a path the browser did not list. **Use text instead**
works without a repository. **Save as goal** on a chat request opens the
same draft with the request and conversation link. A conversation can
originate several goals. Existing
[conversation attribution](internal-orchestrator.spec.md#36-goals-and-conversation-task-origins)
stays intact. Ordinary messages never enable continuation implicitly.

For a spec, resolve the project's chosen ref to a commit and read the selected
Markdown file via a bounded forge file-and-ref reader added to Argus's forge
client (`PrChecker`), using the project's configured
[forge integration](forge-integrations.spec.md) outside any write transaction
(path validation, size cap, TLS verified, no redirects). Where the forge API
cannot serve the file, offer an explicitly requested inspection task under
[project code availability](project-code-availability.spec.md), showing that
task and its cost separately from subsequent automation. Deterministic
extraction (3.1.1) proposes the initial criteria with no model call, so a draft
can be created with the orchestrator disabled.
If the source cannot be read, keep the draft editable and explain why. Never
silently substitute a different revision or treat a guessed summary as the
source.

The draft's scope and criteria are set and the execution mode confirmed before
activation. Admin confirmation of the criteria is recorded
on the goal; only an admin can confirm or withdraw it, and enabling `Automatic`
does not implicitly confirm them. It is optional for a text goal and required,
after an agent review, for a spec goal (3.1.2). Confirmed criteria are trusted operator
requirements; unconfirmed criteria remain untrusted data derived from the source.
Each criterion has a stable id, an observable outcome, what evidence would
establish it and, when available, a source heading or line range. Require at
least one criterion. Allow a human-only sign-off per criterion. Show excluded
sections so a goal covering one slice cannot be mistaken for completion of the
whole spec.

Pin the path, commit, selected excerpt, criteria and admin confirmation state.
**Compare with latest** uses the same forge reader to show a diff on demand. A
moving branch never changes the target. To adopt changes, pause an Active goal (or reopen a
Completed goal), review additions, edits and removals, then confirm a new
revision. Keep history and carry forward verification only where the
criterion, evidence requirement and cited source are unchanged. The same
revision rules apply to edits on text goals. A revision of a paused goal is an
admin's own explicit list after reading the diff, so it takes no agent review;
revising or editing a draft never skips the one it needs.

### 3.1.1 Sort requirements from context

Extraction reads a spec in document order and puts each list item, wrapped lines
included, in one of two lists:

- **Proposed criteria:** checklist items; without any, bullets and numbered
  items; without those, the requirement subheadings.
- **Excluded items:** everything else, each with its text, source reference,
  kind and reason. Items under a section or label whose whole title names
  context are excluded: non-goals and out of scope, glossary and terms, open
  questions, constraints and assumptions, current state and background,
  rationale and alternatives, history and references. So are items that start
  with such a label, items that end in a question mark, bullets outside the
  spec's checklist, and items too short to state an outcome. Prose, tables and
  code blocks are not split into items: each section's text is listed as one
  excluded item, since it may state requirements. Only a line that introduces a
  list ("It supports:") is left out.

A title that only contains such a word ("Constraint solver", "Non-goals and
rollout") excludes nothing. The document's own title, or the section the
operator chose, does not classify what is in it.

A goal holds at most 100 criteria. Candidates past the limit become excluded
items that say so; past 300 excluded items, the response counts the rest in
`omitted_items` and the dashboard shows the number. The preview, the draft and
**Compare with latest** carry both lists. Restoring an excluded item makes it a
criterion, and removing a criterion makes it an excluded item. The lists are
pinned with the source in the goal and its revisions.

### 3.1.2 Review a spec goal before it starts

A spec draft's criteria are proposals: they read as `proposed`, count as neither
open nor pending, and take no evidence, verdict or criterion-linked task
(`409 criteria_review_required`). They become the goal's criteria in two steps:

1. **An agent reviews them.** `POST /api/goals/{id}/criteria-review`
   (`manage_goal` action `review_criteria`, admin or orchestrator) creates an
   ordinary read-only task of kind `goal_criteria_review`, linked to the goal.
   Its agent reads the spec, or only the chosen section, at the pinned commit, keeps only deliverable
   requirements, merges duplicates, adds requirements the extraction missed,
   and checks each one against the repository. A requirement that is already
   satisfied is returned as already met with one to three citations (file and
   line, test or commit) and the commit checked; the kind's result schema
   refuses one without a citation.
2. **An admin confirms.** The finished review is a proposal that changes nothing
   by itself. The goal page shows its criteria, citations and excluded items for
   editing, restoring and removing. `confirm-criteria` applies it, with the
   admin's edited lists when sent (both or neither). Each citation of an
   already-met criterion becomes `external_check` evidence tied to the review
   task, so the criterion starts in **Needs review** under the authority of 3.3.
   The review never verifies anything.

Activation requires both. An item the review does not mention stays excluded, with
the extractor's reason or a note that the review skipped it. The goal's version
moves when a review ends, so nobody confirms a proposal they have not seen. A new
review replaces the earlier one and withdraws its confirmation. While a review
runs or its proposal waits, the draft's lists cannot be edited, because
confirming would overwrite the edit (`409`). Editing them afterwards withdraws the
confirmation but keeps the review. A criterion with the same outcome keeps its
evidence and linked tasks, even in another position; one whose outcome changes
gets a new id and inherits neither. Changing the source requires a new review. Drafts created before this
rule lose their confirmation and need a review too; goals already active do not.

The review is a task, not an assessment cycle, because it needs a repository
checkout and because built-in cycles run on API-key accounts
([built-in orchestrator](builtin-orchestrator.spec.md) 3.4). It may lease only
`subscription` accounts, for its engine and any executor
([account selection](account-selection.spec.md) 3), and never spends a paid API
key. This replaces the earlier rule that assisted extraction was optional. It is
still explicit and separate: creating a draft starts nothing, the review is
requested by its own call (the dashboard's **Create draft & start review** makes
both), and its usage is recorded on its own task.

When the review cannot run, the goal stays a draft that says why: without a
usable subscription account the request is refused
(`409 no_subscription_account`), a spent account leaves the task waiting and the
goal names the block, and a failed or cancelled task is reported with its error
and can be started again.

## 3.2 Show the remaining work

At `#projects/<slug>/goals` list goals with state, verified count, latest
change and next action, filtering Completed and Cancelled goals behind a
toggle. The tray, list and detail view share one status label per goal. Open
`#projects/<slug>/goals/<id>` for a shareable detail view. The
first screen answers the operator's next question even when there are no
running tasks. Example using [task archive](task-archive.spec.md) as a
hypothetical work in progress:

```text
Restore archived tasks                            Active    [Pause]
task-archive.spec.md @ a13c9f2  §3                 [Compare with latest]

Verified 1 of 3       [✓][?][·]                  2 of 6 cycles used
Next  Review the restored task count on the board          [Open #82]

Criterion                          Status          Evidence / work
✓ Restore a terminal task          Verified        #81  API test report
? Include it in board totals       Needs review    #82  Merged PR only
· Restore it twice safely          Open            No task yet

History   #82 merged → board count still needs a before/after check
          #81 accepted → API report verified against §3
```

- **Next** is the last cycle's summary only while the goal is active, unblocked
  and has unverified criteria. Otherwise it is the pause reason, the open
  decision or blocked task, a spec draft's next review step (3.1.2), or that the
  goal is ready to complete.
- The first criterion needing review opens by default, then the first open one.
  **Verify** cites the newest evidence that can verify it and names that evidence
  first; without any, it is disabled.
- **Execution** holds the mode, which is locked while the goal is active, and the
  cycle limit. **Resume** on a goal out of cycles asks for a higher limit first.
  **Cancel goal** asks for confirmation and an optional reason.
- One segment per criterion in source order. Select a segment or row to see
  the source excerpt, expected proof, linked tasks, evidence and verdict.
  Use text labels and keyboard controls. Stack rows on small screens.
- Show **Blocked** with the reason and a direct link to the relevant Inbox
  decision or blocking task dependency. Goal-level escalations open a
  `human`-audience decision (`subject_type: "goal"`, `kind: "question"`, Inbox
  group `goal:<project>`) so the orchestrator never answers its own blocked
  question and Inbox serves as the cross-project queue. Pausing, cancelling,
  completing or revising a goal cancels its moot open goal decisions. Keep task
  state separate from criterion status: in the example, a merged PR proves
  delivery but says nothing about totals.
- **Work** opens the existing [task graph](task-graph.spec.md) with a `goal_id`
  filter so server-side selection anchors on the goal's linked tasks and their
  transitive dependencies (including tasks past the 7-day done cutoff) instead
  of client-side filtering the project's newest 500 tasks. Distinguish
  dependencies outside the goal. Preserve graph limits and visibility. Task
  detail links back to the relevant criteria. Graph truncation never changes
  the verified count.
- **History** records scope changes, work created, decisions, evidence and
  pauses with actor and time. Show progress against the revision in effect
  at each point, including any loss of verification.

## 3.3 Decide what counts

Tasks and criteria have a many-to-many relationship within one non-`global`
project. Each goal–task link records its provenance (`launched_by_goal` or
`linked_existing`). Link existing tasks or create ordinary tasks with the
relevant criteria in their acceptance instructions. A criterion can already be
met before the first task. A retry, split or archived task never changes the
denominator.

Evidence records are typed (`task_artifact`, `task_delivery`,
`independent_review`, `human_observation`, `external_check`) and target
explicit criterion ids, so completing a task linked to several criteria never
moves untouched criteria to **Needs review**. Pre-existing proof may carry
`task_id: null` (for example a commit SHA, check reference or documented human
observation). Submitting typed evidence moves each targeted open criterion to
**Needs review**. Verification records the criterion revision, evidence
reference, tested revision where applicable, reviewer and rationale. A
permitted reviewer can reject evidence with a reason and return the criterion
to **Open**, or revoke verification when new evidence contradicts it. Preserve
every prior verdict in history.

Server-side evidence and role rules follow Argus's three scopes (`admin`,
`orchestrator`, `worker`):

- **No self-verification by summary:** a bare task `result.summary` is never
  accepted as verifiable evidence. A `response`-deliverable task must supply a
  role-tagged artifact, independent review verdict or documented human
  observation.
- **Task success gate:** existing task review, acceptance and
  [deliverable gates](task-deliverable.spec.md) still apply. Evidence from a
  task can be attached earlier but can verify a criterion only once that task
  has `succeeded`. Tasks closed via `accepted_with_deviation` or
  `force_accepted` ([task deliverable](task-deliverable.spec.md) §3.10) cannot
  be auto-verified by an orchestrator; they move targeted criteria to
  **Needs review** for an admin.
- **Reviewer authority:** admins can verify, reject and revoke all criteria
  (including human-only ones). Orchestrators—both the internal orchestrator in
  Automatic mode and external orchestrators in Track only—can submit evidence
  and verify, reject or revoke **non-human** criteria against the approved
  evidence requirement; they can never verify or revoke a human-only criterion.
  Workers receive `403` on all goal endpoints.

**Complete** requires every current criterion verified and no non-terminal
(`not in {succeeded, failed, cancelled}`) task with `launched_by_goal`
provenance. For a spec goal, once both hold, dispatch one final ordinary
task via create_task with goal_id and goal_spec_update_version set to the
current goal version. Automatic mode uses its existing dispatch budget.
Track only requires explicit dispatch. Generate the brief from the pinned
scope and verified outcomes. Require repository write access and a merged
documentation PR without deviation or no-op. Report partial coverage and
remaining work using the project's conventions. Preserve the pinned source.
Before closing, read the merged PR outside the write transaction. Require
the source path among its changes and readable Markdown at the same head.
Retry an unavailable forge read. Unlink a terminal update to replace a wrong
delivery. A failed or cancelled update can be replaced directly. New work, a revised scope,
reopening or a changed verdict invalidates the update. Recheck all gates
atomically and record the update task in the report. Show a final report linking
each verdict to its proof and the exact scope covered. Keep the report until
explicitly reopened. Reopening names the affected criteria, returns them to
Open and leaves the goal paused for review.

## 3.4 Continue within limits

Stored goal states are `draft`, `active`, `paused`, `completed` and
`cancelled`. `waiting` and `blocked` are derived idle reasons on an `active`
goal (from in-flight linked work or open blocking decisions/dependencies), not
separate stored states. Activation moves a `draft` to `active`. `paused`,
`completed` and `cancelled` stop continuation. An operator can pause or cancel
either mode and discard a draft by cancelling it. Reopening a cancelled draft
returns it to `draft`; reopening a previously active cancelled goal or a
completed goal returns it to `paused`.

**Track only** lets admins and external orchestrators link work, assess
evidence and close the goal manually without queuing automatic assessments.
**Automatic** explicitly delegates autonomous continuation to orchestrators—both
the [internal orchestrator](internal-orchestrator.spec.md) and any external
`orchestrator`-scoped agent. Show and confirm the required finite cycle budget
before activation (default `6`, bounds `1`–`50`). Admins can switch modes or
extend the budget while paused (or extend when exhausted). Existing goals keep
their history when automation is disabled.

1. On activation, resume, or a relevant change to linked work (terminal
   `succeeded`/`failed`/`cancelled`, or `blocked` when no `orchestrator`- or
   `any`-audience task decision is already open for the inbox loop), evidence,
   or a resolved Inbox decision on the goal, persist a pending assessment and
   emit `goal.assessment_queued` on the in-process event bus. Combine pending
   changes into one assessment. Wait for a change when linked work is underway.
   Never poll a model for progress. Tasks entering `in_review` or `blocked` on
   an orchestrator decision remain in the normal inbox flow; once resolved and
   the task transitions, the goal wakes cleanly without racing `Updates`.
2. **Goal-turn transport and enforcement:** any registered `orchestrator`-role
   agent (built-in or external) may claim pending `Automatic` goal assessments
   through `GET /api/agents/me/goals/claim` and finish them via
   `POST /api/agents/me/goals/{id}/cycles/{cycle_id}/finish`, executing each
   turn with the server-issued cycle context header (`X-Argus-Goal-Cycle`,
   analogous to `X-Argus-Chat-Turn`). Only the agent that reserved a cycle may
   use or finish it (`403`). External orchestrators connected via MCP
   may also discover active `Automatic` goals needing attention via
   `GET /api/goals?needs_attention=true` (`list_goals(needs_attention=True)`,
   which leaves out goals with a live cycle, an open goal decision or a retry
   that is not due yet),
   wake on `goal.assessment_queued` through `wait_for_events(inbox=true)`, and
   advance the goal directly. Their action outside a live cycle clears the
   pending assessment only when linked work in flight or an open goal decision
   is left to wake the goal; an admin's action never clears it. Built-in per-step model spend
   (`POST /api/agents/me/goals/{id}/usage`) counts against
   `orchestrator.daily_budget_usd`, attributes to the Orchestrator row in Cost,
   and built-in cycles share `orchestrator.max_concurrent_turns` with its chat
   turns. Each external agent may hold that many cycles of its own, which never
   take a chat slot.
3. Reserve one cycle before starting a goal turn. Assess the evidence, record
   verdicts and choose the next actions: complete the goal, wait for existing
   work, answer blocking task decisions, open a `human` goal decision in Inbox,
   or dispatch up to `5` independent ordinary tasks (`MAX_DISPATCHES_PER_CYCLE`)
   for distinct open gaps. The orchestrator plans from the selected scope,
   grouping related acceptance criteria into reviewable changes, sequencing
   dependencies and splitting large outcomes as needed. Markdown suggestions
   describe outcomes and never prescribe a task count. Reuse matching work and link created tasks directly
   to target `criterion_ids` (`goal_id` / `goal_criterion_ids` on `create_task`,
   or on a task draft, which links when it is published; an `Idempotency-Key`
   replay changes nothing on the goal)
   so deviation review and repeated-failure tracking apply from creation. Check
   for completion before spending another cycle. During a goal turn, the API
   enforces the per-cycle dispatch cap (`5`) server-side across every
   work-creating or work-releasing path: `create_task` is deduplicated by
   `(goal_id, cycle_id, digest)` across retries; `retry_task` and `unblock_task`
   count toward that same cap and are restricted to tasks already linked to the
   goal; `create_task_draft`, `publish_task_drafts`, `run_routine` and
   `force_accept_task` are refused with `403 goal_turn_restricted`.
4. **Budget, waiting, failure and interruption limits:**
   - **Waiting is not no-progress:** a cycle that leaves the goal with
     non-terminal linked tasks (`idle_reason: "waiting"`), an open blocking
     decision (`idle_reason: "blocked"`), or that answered a linked task
     decision (`answer_decision` / `answer_decisions`) must never auto-pause as
     `no_progress`. Pause for `no_progress` only when no linked work is
     in-flight, no blocking decision is open, and the cycle took no actionable
     step.
   - **Budget & interruption:** pause with a visible reason if the next turn
     would exceed the cycle budget, the daily orchestrator budget is reached
     mid-turn, or a permanent configuration error prevents execution. If a
     reserved cycle aborts before any model step due to a transient error,
     quota limit, timeout or process restart, release the reservation instead of
     burning a cycle **and requeue** the pending assessment with bounded
     backoff (30 s, 2 min, 5 min); after 3 consecutive pre-spend aborts, pause
     the goal with the failure reason instead of looping forever. The backoff
     never delays an event that arrived during the cycle. Any write made under
     the cycle header (a dispatch, evidence, a verdict, a link, an escalation)
     counts as model spend, so a cycle that did work is never refunded. If it aborts
     after model spend, keep the cycle consumed and pause with the interruption
     reason. An explicit `paused` or `aborted` outcome is kept even when work is
     in flight. A built-in turn that escalated before reaching the daily budget
     finishes as `blocked`, because pausing would cancel its question. Built-in
     goal turns share the same quota failover, `auth_rejected`
     handling, and credential redaction as chat turns.
   - **Repeated failure:** 2 consecutive attempts or cycles failing on the same
     criterion with the same failure class and no new evidence or scope
     revision opens a `human` decision and pauses automatic dispatch until
     resolved. Answering an open goal decision records the answer in goal
     history, delivers it to the next goal turn prompt, and wakes the active
     goal through the pending-assessment queue. The cycle limit bounds
     assessments and dispatches, not total worker spend; existing spend limits,
     retries and approval policies apply.

**Pause** stops new automatic decisions and dispatches. Already created tasks
follow their own lifecycle and remain linked with their controls. **Resume**
reassesses accumulated changes once and requires an explicit budget extension
if exhausted. **Cancel** ends pursuit, cancels open goal decisions and retains
evidence. A paused or cancelled goal never wakes itself.

## 3.5 Permissions and way back

| Action | `admin` | `orchestrator` | `worker` |
| --- | --- | --- | --- |
| Read goals, history, graph focus | Yes | Yes | `403` |
| Draft, edit criteria, adopt revision | Yes | Draft only; revision approval admin-only | `403` |
| Start a criteria review | Yes | Yes | `403` |
| Confirm or withdraw criteria | Yes | `403` | `403` |
| Activate `Track only`, link/unlink tasks, submit evidence | Yes | Yes | `403` |
| Verify, reject or revoke non-human criterion | Yes | Yes | `403` |
| Verify, reject or revoke human-only criterion | Yes | `403` | `403` |
| Enable `Automatic`, switch mode, extend cycle budget | Yes | `403` | `403` |
| Pause, resume, cancel, reopen, complete | Yes | Pause / complete (`Track only` or all verified); resume/reopen admin-only for `Automatic` | `403` |

| Way in | Way out | Where it shows |
| --- | --- | --- |
| Create draft | Cancel draft (reopen returns to `draft`) | Project Goals tab |
| Start a criteria review | Cancel its task, or start another | Goal page, goal tray, History |
| Confirm criteria | Withdraw the confirmation, edit the draft, or review again | Goal header, History |
| Exclude a spec item | Restore it before confirming; adopt a revision later | Spec preview, goal page |
| Activate (`Track only` / `Automatic`) | Pause, switch mode while paused, or Cancel | Goal header, History |
| Verify criterion | Revoke verification (returns to `Open`) | Criterion row, History |
| Complete goal | Reopen named criteria (returns to `paused`) | Final report, History |
| Open `human` goal decision | Answer in Inbox (wakes active goal) or Pause/Cancel goal (cancels decision) | Goal header, Inbox |

# 4. Open Questions

- Should a later merged commit touching the cited spec or code path
  automatically mark previously verified criteria as needing re-verification
  (based on `tested_revision`), or remain an explicit manager revocation?

# 5. Constraints

- Single node: SQLite and the in-process event bus only. Persist pending
  assessments and recover them on restart. Fence goal writes by
  `(goal_version, cycle_id)` and deduplicate task creation by
  `(goal_id, cycle_id)` across retries. Re-check goal state and version at
  dispatch so a stale turn cannot launch work after pause or scope change.
  Use `Database.write()` and `tx.now`. Keep forge, network and model calls
  outside write transactions.
- Scope and trust: enforce the §3.5 scope matrix identically on REST and MCP;
  refuse goals on `global` (`422`). A goal grants no extra repository or
  integration access. Treat raw spec Markdown, diffs and task artifacts as
  untrusted DATA ([prompt-data isolation](prompt-data-isolation.spec.md));
  admin-confirmed criteria are trusted operator requirements, while unconfirmed
  criteria remain untrusted.
- Engines: worker tasks launched for a goal use the normal task contract
  across all active worker engines (Claude, Codex, Cursor, Antigravity/`agy`,
  Muse, custom, local and opt-in `dsh`; Copilot is retired and never leased,
  [engines](engines.spec.md)). **Automatic** continuation runs on the built-in
  orchestrator (which requires a built-in-capable account: `anthropic` API key,
  `openai` API key, `custom` or `local`,
  [built-in orchestrator](builtin-orchestrator.spec.md) §3.4) or on any
  external `orchestrator`-scoped agent connected over REST/MCP.

# 6. Implementation Consequences

1. **Tracking and forge reader first.** Add a migration for goals, revisions,
   criteria (with admin confirmation state), goal–task links (with provenance),
   typed evidence and pending assessments, plus
   `subject_type = "goal"` support in decisions and Inbox.
   Add the bounded forge file/ref reader to `PrChecker` and the `goal_id`
   anchor filter to `GET /api/projects/{slug}/task-graph`. Expose one service
   through typed REST under `/api/projects/{slug}/goals` and a compact manager
   MCP surface (`list_goals`, `get_goal`, `manage_goal`,
   `review_goal_criterion`) to limit first-turn token cost. Apply the §3.5
   role checks on both transports, update `orchestrator_builtin/tools.py`
   classification, run `make openapi` and report the `make tool-tokens` delta.
2. **Dashboard and companion spec updates.** Add the project Goals tab,
   coverage view, history, graph focus and chat **Save as goal** shortcut,
   plus the Specs tab and its listing route from
   [project specs](project-specs.spec.md).
   Update [dashboard navigation](dashboard-navigation.spec.md),
   [task graph](task-graph.spec.md),
   [internal orchestrator](internal-orchestrator.spec.md) (§2, §3.6, §3.8 for
   first-class goals and the chat shortcut) and
   [built-in orchestrator](builtin-orchestrator.spec.md) (§3.6 tool profile).
   External orchestrators use the same tracking operations without a hosted
   chat.
3. **Bounded automatic continuation.** Add durable cycle reservations, wake
   handling, the goal-assessment claim route (open to built-in and registered
   external orchestrator agents), cross-project discovery (`GET /api/goals`),
   `wait_for_events(inbox=true)` waking on `goal.assessment_queued`,
   `X-Argus-Goal-Cycle` fencing, per-cycle bounded multi-dispatch (cap `5`)
   with atomic `goal_criterion_ids` linking, pre-spend abort requeue with
   backoff, and shared failover/auth/redaction in `goal_turn.py`. Update
   [built-in orchestrator](builtin-orchestrator.spec.md) (§3.6),
   [MCP operations](mcp-operations.spec.md) (§3.3), and the
   `argus-orchestrator` skill.
4. **Criteria review.** Add migration `0115_goal_criteria_review.sql` (the review
   table and the `goal_criteria_review` kind), `goals/criteria_review.py`, the
   context sorting in `goals/markdown.py`, and the account-kind restriction in
   account selection.

## Verification boundary

- Commands:
  - `uv run pytest apps/api/tests/test_goals.py apps/api/tests/test_goal_criteria_review.py apps/api/tests/test_goals_automatic.py apps/api/tests/test_builtin_orchestrator.py apps/api/tests/test_task_graph.py`
  - `pnpm --filter @argus/dashboard typecheck` and `pnpm --filter @argus/dashboard test`
  - `make check`, `make tool-tokens`, `python3 scripts/check_specs.py`, `python3 scripts/validate_docs.py`, `make language-lint`
- Verified: unit and integration tests covering `global` refusal, worker/orchestrator/admin §3.5 scope checks on REST and MCP, bounded forge file-and-ref reading (`PrChecker.read_markdown_file`) with path validation and 256 KiB cap, deterministic extraction on fixtures shaped like two real specs, the criteria review from request to activation (citations, unmentioned items, restored items, re-review, failure and refusal), subscription-only leasing, inspection-task fallback, compare-with-latest diff, scope revisions and verification carry-forward, typed evidence and verdict gates (including bare `response`-deliverable refusal, task `succeeded` gate, and `human_only` admin gate), completion and reopen, Inbox `goal:<project>` decisions, task-graph `goal_id` anchor, task detail back-links, automatic cycle coalescing, `X-Argus-Goal-Cycle` fencing, multi-dispatch cap (5/cycle) and digest deduplication, atomic `goal_id`/`goal_criterion_ids` task linking, `403 goal_turn_restricted` routes, restart recovery before vs after spend, pre-spend abort requeue with backoff and retry cap, waiting vs `no_progress` guard, `answer_decision` progress tracking, `goal_turn.py` end-to-end built-in loop (activation → dispatch → completion, quota failover, answered-decision context, `<65k` core profile tools), external orchestrator cross-project `list_goals(needs_attention=True)` + `wait_for_events(inbox=True)` flow, cycle budget exhaustion, repeated unchanged failure escalation, and dashboard Goals list, detail, coverage strip, graph focus, and routing.
- Not verified: the judgement of a live agent on a real spec review; live production forge repositories or live cloud model calls during automatic goal cycles.
