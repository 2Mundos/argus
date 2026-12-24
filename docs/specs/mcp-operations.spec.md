---
status: implemented
created: 2026-10-18
updated: 2026-12-24
---

# MCP operations

# 1. Purpose and Scope

Let an orchestrator agent run Argus through MCP alone, for two journeys, with no
ad hoc REST scripts:

1. **Inbox:** list what is in review, blocked or awaiting approval; read the
   selected questions and evidence; answer, accept or reject; read the effects back.
2. **Fleet:** inspect pools, instances and agents as they were actually observed;
   change operational options, drain workers and recycle idle ones safely; wait
   for the result.

Responses must be **compact by default, complete on demand**. Every list returns a
total, an explicit page and an "omitted" note, so a page is never mistaken for
the whole set.

Every new capability is a REST endpoint first. The MCP tool is a thin call to it,
as worker lifecycle 3.7 requires. Dashboard, REST and MCP share one service and
one authorization rule.

## Coverage audit (2026-10-18, `a790f47`)

MCP has 29 tools. `tools/list` returns all of them to every token, worker or
admin, about 18.7 KB of schema. The largest are `create_task` (1.4 KB),
`route_task`, `complete_task` and `create_worker`.

| Need | REST today | MCP today | Gap |
| --- | --- | --- | --- |
| List tasks | `GET /tasks?state&limit` (≤500) | `list_tasks(state, limit)` | no project/kind filter, cursor, total, or projection; every row carries full `spec` and `result` |
| Read tasks | `GET /tasks/{id}` | `get_task` | one per call; no projection |
| Edit a task | `PATCH /tasks/{id}` | `edit_task` | covered by [task edit](task-edit.spec.md): same fields, version precondition and errors |
| Task cost | `GET /tasks/{id}/cost` | `get_task_cost` | covered by [task cost](task-cost.spec.md): same figures and task read scope |
| Draft and publish tasks | `/task-drafts`, `POST /task-drafts/publish` | `create_task_draft` … `publish_task_drafts` | covered by [task drafts](task-drafts.spec.md): versioned drafts, idempotent publish, `atomic` or `partial` on both surfaces |
| Unblock / retry | `POST /tasks/{id}/unblock`, `/retry` | — | **not exposed** |
| Decisions | `GET /decisions?state&subject_id`, `GET /decisions/{id}` | `list_decisions()` (open only, no args) | filters **not exposed**; no project/kind filter; no `get_decision` |
| Answer | `POST /decisions/{id}/answer` | `answer_decision` | a retry fails with `409 decision_not_open` (no idempotent replay); one at a time |
| Preview | `GET /decisions/{id}/preview?choice&text&request_id` | `preview_decision` | read-only, advisory; see 3.2c |
| Artifacts | `GET /tasks/{id}/artifacts`, `GET /artifacts/{id}/content` | upload only | list and read **not exposed**; no range read; no integrity check |
| Agents | `GET /agents`, `/agents/{id}`, `POST /agents/{id}/drain` | `list_agents` | get and drain **not exposed** |
| Pools | `GET/PUT /pools/{name}`, scale, launch | `list_pools`, `scale_pool`, `launch_worker` | `PUT` replaces the whole pool and has no precondition; `launch_worker` requires `expected_desired_replicas` or `unconditional` ([worker launch 3](worker-launch.spec.md)) |
| Instances | `GET /instances`, `/{id}`, `/{id}/logs`, terminate | — | **not exposed**; no observed image digest or version |
| Events | `GET /events?before`, SSE stream | — | **not exposed**; no bounded wait |
| Totals | `GET /overview` | — | **not exposed** |

Findings outside the gap list:

- **Credential exposure:** `Pool.env` values reach every manager-scope reader,
  including MCP `list_pools`. Templates may put tokens there.
- **Read scope:** narrowed in [worker-read-scope](worker-read-scope.spec.md):
  workers only see leased tasks/artifacts and project-scoped knowledge/events;
  orchestrators and admins stay global.

# 2. Non-Goals

- No shell, SQL, filesystem, Docker or generic-HTTP tools, and no "call any
  endpoint" escape hatch.
- No mandatory LLM summaries. Summaries are projections of stored fields.
- No "accept all" or "answer all" call. A batch takes an explicit answer for
  each id.
- No Git, PR or CI management. NanoClaw/worker runtimes own checkout,
  delegation, gates, PR and CI. Argus tracks references and state.
- No new authority. A tool never grants what REST denies: no Production access,
  no budget or attempt expansion, no product decisions.
- No new required service, no distributed architecture (single-node spec).
- Browser QA, human consent and environment access stay task-specific.

# 3. Decisions Made

## 3.1 Shared conventions for list reads

- **Page envelope** for every new list:
  `{items, total, has_more, next_cursor, omitted}`. `total` counts every match
  of the filters and is computed in the same read transaction as `items`, as one
  snapshot. `omitted` names the fields left out by the projection and any field
  that was truncated.
- **Keyset cursors** are opaque strings encoding `(sort key, id)` and the
  filters. A cursor reused with different filters is refused with
  `400 cursor_mismatch`. Default `limit` is 25, max 100.
- **Projections:** `view=summary` (the default) or `view=detail`. Summary carries
  ids, title, state, kind, project, age, attempt, version, and references (ids)
  to decisions, artifacts and dependencies. A task summary also keeps the short
  operational fields the board shows (assignee, lease, block reason, progress
  note). It carries no `spec`, `result`, `input`, `question` or `payload` bodies,
  and no `models`; its free text (`block_reason`, `progress_message`, and an
  inbox row's `question`) is cut to **300 characters** (`SUMMARY_CHARS`), with the
  full length in `truncated`. Twenty task summaries stay under 15 KB.
  Detail carries the full model, but every free-text field over **4 KB** is cut,
  and each item says so with `truncated: {field: full length in bytes}`. A
  single-item read (`GET /tasks/{id}`, `GET /decisions/{id}`) stays whole.
- **Summary reads skip bodies.** `list_tasks` and `get_tasks` select the summary
  columns only (`LIST_COLUMNS` in `tasks/views.py`): not `spec`, `acceptance`,
  `input`, `required_capabilities`, `result`, or `error`. `view=detail` still
  returns those fields, loaded per id. The JSON shape does not change.
- **Newest-first indexes.** Partial indexes `tasks_active_newest` and
  `tasks_archived_newest` on `(created_at, id)` match `archived_at IS NULL` and
  `IS NOT NULL`. The list's `ORDER BY created_at DESC, id DESC` uses them, and
  `COUNT(*)` of active tasks uses `tasks_active_newest` (migration
  `0035_tasks_newest`).
- **Version:** each task and pool exposes `version` (its `updated_at`, ISO). Writes
  that need concurrency protection take `expected_version` and fail with
  `409 stale_version` and the current version.

## 3.2 P0 — inbox and evidence

- **`GET /api/inbox`** (manager scope) → MCP `get_inbox(project?, states?,
  decision_kinds?, view?, limit?, cursor?)`. Rows come from tasks in
  `blocked | in_review | awaiting_approval`, plus claimed tasks with
  `quiet_at` set ([stall visibility](stall-visibility.spec.md) 3.4), plus open
  decisions whose subject is not a task (pool policy, knowledge). Each row joins
  the task with its open decision, if any, and adds `age_s`, `decision_id`,
  `decision_kind`, `audience`, `artifact_ids` (the current attempt's) and
  nullable `last_signal_at` and `last_signal_source`. The response also carries
  `totals_by_state` and
  `totals_by_decision_kind` for the filtered set, from the same snapshot. A row
  about another subject counts under its subject type (`pool`), and a task with
  no open decision under `none`. `states` keeps only task rows. Order: oldest
  first, by when the row started waiting. Pending tasks stuck behind a failed or
  cancelled dependency are rows too
  ([task dependencies](task-dependencies.spec.md) 3.2).
- **Stuck flag:** a task row whose current block reason (`blocked`, dated by
  `updated_at`) or progress message (dated by `progress_at`) is at least
  `inbox.stuck_after_s` old (global setting, default 21600 s, minimum 60) carries
  `stuck {kind: block_reason|progress, reason, since, age_s, threshold_s}`, else
  `null`. It is derived on read and changes no row set, order or total. Limit: no
  column records when a block reason was set, so any task edit that bumps
  `updated_at` restarts the clock.
- **Inbox groups and impact:** `GET /api/inbox` and `get_inbox` also take
  `blocking_only` (bool, default false) and `order` (`age` default | `impact`),
  and return the same data to the dashboard, MCP and REST.
  - *Impact* is derived only from task rows and `task_deps`. A row's `blocks` lists
    the tasks that cannot proceed until it is resolved: its own task when that task
    is `blocked`, plus the direct dependents (`task_deps.depends_on_id` = the row's
    task) that are not in a terminal state (`succeeded | failed | cancelled`). It
    is `[]` for pool and knowledge rows. Each entry is `{id, title, state}`;
    `impact` is its length. Nothing else is inferred.
  - `blocking_only=true` keeps only rows with `impact >= 1`, in `total`, totals and
    `groups` alike. `order=impact` sorts by `impact` descending, ties by age
    (oldest first); `order=age` is the existing order. The cursor carries the order.
  - Every row has `group`, `decision_kind` (the type: `question`, `review`,
    `approval`, `policy`, `knowledge`), `age_s`, `blocks` and `impact`.
  - `groups` covers the whole filtered set (not just the page), one per project and
    task: `{key, project, subject_type, subject_id, title, open_decisions,
    oldest_age_s, stalled_tasks}`. A task's rows form the group `task:<id>`; open
    pool decisions form `pool` (project `null`); knowledge proposals form
    `knowledge_proposal:<project>`; a [routine](routines.spec.md) disabled after
    failed runs forms `routine:<project>`. `open_decisions` counts rows with an open
    decision, `oldest_age_s` is the age of the group's oldest row, and
    `stalled_tasks` is the number of distinct tasks in the group's `blocks`.
    Groups follow the requested order (`impact`: `stalled_tasks` desc, then age).
  - The dashboard Inbox reads `/api/inbox` (detail view) and splits the rows by
    `decision_kind` (`question`, `approval`, `review`, `knowledge`, `policy`,
    then `none` for a row with no open decision). Each kind is a section with
    its count. Project headings and task groups stay inside that section. The
    manager can tick up to 20 open decisions (the `answers` batch limit). Each
    ticked decision carries its own answer (choice and/or text). A confirmation
    step lists every decision with the answer that will be sent, and sends
    `POST /api/decisions/answers` only on confirm; nothing is answered
    automatically. The result of each item is shown (`ok`, `replayed`, or the
    error message). Retrying failed items resends them with the `request_id`
    first generated for that item, so a retry never duplicates an answer.
    Accept/reject and audience rules are unchanged.
- **Inbox empty-state copy is scoped to a completed, unfiltered empty read.** The
  Inbox dashboard shows the empty state only when the read completed successfully
  (no error) and returned no rows. With the blocking-only filter on it says
  "Nothing matches the blocking-only filter.", and without it says
  "Nothing waiting for a decision.". A filtered result never claims the whole
  queue is clear, and the message is not shown during a failed or loading read.
- **Actionable projection** (opt-in): `GET /api/inbox?view=actionable` → MCP
  `get_inbox(view="actionable", forge?)`. It is a projection of the same rows,
  filters, order, totals and groups as the inbox above, not a second inbox.
  Without `view=actionable` the request and response are unchanged, field for
  field. It lets an orchestrator decide what to do next from one call, instead
  of `get_inbox` plus `get_decision`/`get_tasks`/`get_task_continuation`/
  `get_task_delivery` per row. Everything in it is read-only and advisory.
  - *Rows:* each item is the ordinary inbox row (`task` and `decision` stay
    `null`, as in `summary`) plus `actionable`:
    `{question, spec_excerpt, options, authority, effects, next, impact,
    checklist, wip, transfer, delivery, ci, decision_state_changed}`.
    `question` is the open decision's text and `spec_excerpt` the task spec's
    start (the original spec, before its `## Clarifications`). Both are
    `{text, bytes, truncated, ref}`: `text` is the whole value when it fits
    the cap (question 2 KB, excerpt 512 B), else its start with `truncated:
    true` and `ref` naming the whole-item read (`GET /api/decisions/<id>`,
    `GET /api/tasks/<id>`). `bytes` is the full length. Free text is redacted
    (`argus_core.redact`) before it is cut.
  - *Authority:* `{audience, answerable_by, caller_role, caller_may_attempt,
    reason}`. `answerable_by` is the scopes the decision's audience admits
    (`human`: `admin`; `orchestrator`/`any`: `orchestrator`, `admin`); a review of
    a task with `review: human` admits `admin` only, as the review transition
    does. A row without an open decision is answerable by its task action
    (`unblock_task`, `retry_task`, …), which any manager may call. Nothing here
    is a grant: the server re-checks authority, state and options on the real
    call, and `caller_may_attempt` only says the call is not refused up front.
  - *Next action:* `next: {action, args, reason}` is a hint built from stored
    facts, never executed by Argus and never an approval. Actions: `answer_decision`
    (with `decision_id` and, for a known option set, no preselected choice),
    `escalate_to_human` (the caller may not answer), `unblock_task`,
    `set_project_repository` (a task blocked with `env_repository_unconfigured` and
    an admin caller: set the project's repository, then `unblock_task`; any other
    caller gets `escalate_to_human`, because only an admin may change it),
    `raise_task_budget` (a task blocked with `budget_exhausted`: `edit_task` with a
    higher `budget_usd`, or `cancel_task`; [task cost](task-cost.spec.md) 3.6),
    `retry_dependency` (a failed or cancelled dependency), `inspect_stall` (a
    quiet claim: `get_task_log`, `steer_task` or `release_task`), `reread` (the
    decision changed during the read) or `none`. A merged PR never yields
    "accept"; the review stays the existing decision
    ([task delivery](task-delivery.spec.md) 3.4).
  - *Effects:* one `{choice, effect}` per option, from the existing answer
    rules (`decisions.service._apply_answer`): question → the answer becomes a
    clarification and the task returns to `ready`; approval/task policy →
    `approve` starts the task, anything else cancels it; review → `accept`
    succeeds the task, `reject` returns it to `ready` with the notes in its spec
    (no failure counted); pool policy → `approve` applies the requested scale,
    `reject` keeps it; routine policy → `approve` re-enables it; knowledge →
    `accept` applies the proposal, `reject` discards it. A kind or subject the
    rules do not cover is `effects: "unknown"`; a row without a decision has `[]`.
  - *Impact:* `{direct, transitive}`, each `{count, items, omitted}` over
    non-terminal tasks reachable through `task_deps` from the row's task.
    `direct` is the tasks that depend on it; `transitive` everything reachable
    beyond them. A task reachable by several paths is counted once, a direct
    dependent is never repeated in `transitive`, the row's task is in neither,
    and cycles end. `items` ({id, title, state}) are capped at 10 per list;
    `omitted` = `count − len(items)`. The row's own `blocks` and `impact` keep
    their meaning above.
  - *Continuation:* `checklist: {state, total, pending_count, pending,
    omitted}` from the effective continuation ([task
    continuation](task-continuation.spec.md)): `state` is `structured`,
    `unstructured` or `unknown` (not a task); `pending` lists at most 10 items
    not `done` ({id, text ≤200 B, status, source}).
    `wip` is the stored WIP; `transfer` is consumer-transfer evidence: a
    `checkpoint:<id>:<sha256>` WIP reference
    ([task checkpoint](task-checkpoint.spec.md) 3.4) or an `env_checkpoint_*`
    block reason. Either is `unknown` when nothing is stored.
  - *Evidence values* (`wip`, `transfer`, `ci`, and the parts of `delivery`) are
    `{value, source, observed_at, status, error}`. `source` is `worker_claim`
    (sent by the worker holding the task: continuation provenance
    `worker_reported` or `runtime_observed`, which Argus has not checked),
    `stored_observation` (recorded by Argus or an orchestrator: `argus_event`,
    `orchestrator`) or `live_forge` (read from the forge during this request).
    A worker claim is what the worker said, never presented as verified. `status`
    is `unknown` (nothing known; `value` null), `stale` (stored and observed more
    than 1 h before `snapshot_at`, or no time recorded), `fresh` (a live read, or
    stored within 1 h), or `conflict` (see delivery). Checklist items carry the
    same `source`.
  - *Delivery and CI:* `delivery: {status, headline, stored, live, flags}`.
    `stored` is the newest PR artifact in the continuation (state and observation
    time as recorded). `live` is read only with `forge=true`, through
    `tasks.delivery.reference` and the app's `PrChecker` (its 5 s timeout, 15 s
    cache and shared requests; no other credential path). When both are known and
    their states differ, `status` is `conflict`, both values are shown with their
    times, and `headline` is the newer (the live read). Otherwise `headline` is
    the live value when known, else the stored one. A merged PR adds the
    `delivery_merged_pending_review` flag and nothing else: it neither accepts
    the review nor changes the suggested action. `ci` is always `unknown`
    (Argus stores no CI result); it is an extension point, as is delivery
    preflight: future evidence is added as optional fields that read `unknown`
    when absent. Decision previews are available separately (3.2c).
  - *Forge reads:* opt-in with `forge=true` (default false: no network call). At
    most 5 rows per request are read (`forge_reads` in the response; rows past
    it get `error: "read_budget"`), concurrently, within a 6 s budget for the
    whole request. They run after the DB snapshot is closed, on a separate read
    connection, never inside a transaction. A read that fails or runs out of
    time leaves `live` as `unknown` with an `error` class: `timeout`,
    `unavailable` (the checker returned unknown: no credential, HTTP error,
    network), `no_reference` (no unambiguous PR), `read_budget`, or
    `not_requested` (`forge` was false). No
    credential, request URL, response body or exception text is returned.
  - *Two clocks:* `snapshot_at` is the time of the one DB read transaction that
    produced every stored value, total and group on the page. `external` says how
    live values were obtained: `{in_snapshot: false, requested, started_at,
    finished_at, budget_s, reads, timed_out}`. Each live value carries its own
    `observed_at`, taken when the forge answered; it is not part of the atomic
    snapshot.
  - *Answered during inspection:* after the external reads, the open decisions
    on the page are read again. A decision no longer open has
    `decision_state_changed: true` and `next.action = "reread"`; the row still
    shows the snapshot's question so the change is visible, not hidden.
  - *Budgets and pages:* `limit` is capped at 25 in this view. Rows are added while the page's JSON stays under 64 KB (at least one
    row); a page cut short has `has_more: true` and a `next_cursor` after its
    last row, and says `budget_cut` in `omitted`. `total`, totals and groups
    still cover every match. The cursor carries `view` and `forge`, so it is
    refused (`cursor_mismatch`) with other projection options. Truncation is
    always explicit: `truncated`/`ref` on text, `omitted` counts on lists.
  - *Authorization and errors:* manager scope, as `GET /api/inbox` (a worker gets
    403). A forge failure never fails the request. Invalid parameters are 422; a
    bad cursor is `400 invalid_cursor` or `cursor_mismatch`. Decision payloads,
    pool `env`, account data and artifact contents are never included.
- **`GET /api/tasks`** gains `project`, `kind`, repeated `state`, `view` and
  `cursor`. It always returns the page envelope. The dashboard moves to the new
  shape in the same PR, so the generated client keeps a single response type.
  The Tasks tab requests up to five pages of 100 summaries, draws the first page
  when it arrives, and appends the rest. Changing active/archived drops the list
  on screen; a live refetch of the same list does not.
- **Task search and prerequisites:** optional `q` on `GET /api/tasks` /
  `list_tasks`, and `GET /api/tasks/{id}/prerequisites` /
  `get_task_prerequisites`, are specified in
  [task discovery](task-discovery.spec.md). Search is literal substring only;
  prerequisite evidence is read-only and does not change `depends_on`.
- **Batch read:** `GET /api/tasks?ids=a,b,c&view=detail` (≤50 ids) → MCP
  `get_tasks(ids, view)`. Unknown ids come back in `missing: [...]`; nothing
  fails as a whole. `ids` takes no other filter or cursor (`422 ids_exclusive`).
- **Task log:** MCP `get_task_log(task_id, attempt?, after?, limit?)` reads the live
  log tail like `GET /api/tasks/{id}/log` ([task live log](task-live-log.spec.md) 3.5),
  with REST's permissions; it is listed to every scope. `append_task_log(task_id,
  attempt, lines, source?)` wraps `POST /api/tasks/{id}/log` for workers and
  orchestrators, with REST's limits.
- **Task changes:** MCP `get_task_changes(task_id, attempt?)` reads the attempt's
  workspace diff snapshot like `GET /api/tasks/{id}/changes` ([task
  changes](task-changes.spec.md) 3.6), with REST's permissions; listed to every scope.
- **Task graph:** MCP `get_task_graph(project, include_done?)` wraps `GET
  /api/projects/{name}/task-graph` ([task graph](task-graph.spec.md) 3.1): nodes,
  edges and `truncated` in one snapshot. Listed to orchestrators and admins;
  workers read the REST route for the tasks they leased.
- **Task steering:** MCP `steer_task(task_id, message)`, `list_task_steers(task_id,
  attempt?)` and `cancel_steer(task_id, steer_id)` wrap the steer routes
  ([task steering](task-steering.spec.md) 3.8). Listed to orchestrators and admins.
  `heartbeat` passes `steer_acks` through and returns `steers` for renewed leases.
- **Decisions:** MCP `list_decisions` exposes REST's `state` and `subject_id`
  filters and the new `project` and `kind` filters, with the page envelope. Add
  MCP `get_decision`.
- **Artifacts:** MCP `list_artifacts(task_id, attempt?, role?)` returns metadata
  plus `in_result`, which says whether the task's result lists the artifact. It
  is the whole list for one task, not a page: a task's artifacts are bounded by
  its attempts.
- **Artifact roles:** an upload may declare an optional `role`, one of
  `report | delegate_report | policy_snapshot | qa_receipt | other`. This needs
  a migration, and existing artifacts get `null`. The role is declared at upload,
  never inferred from the name. MCP `upload_text_artifact` gains `role`.
  MCP `read_artifact(artifact_id, offset=0, max_bytes=16384)` returns UTF-8 text
  for `text/*` and JSON media types, or `binary: true` with no bytes otherwise.
  Size, SHA-256, `created_by` and the attempt come back every time. It never
  splits a UTF-8 character: a read ends before one and `next_offset` resumes
  there. REST serves it as `GET /artifacts/{id}/text?offset&max_bytes`
  (64 to 65536), and gets `Range` support on `/content` and
  `GET /artifacts/{id}` for metadata.
- **Attachments:** an orchestrator or admin can attach evidence (screenshots,
  ZIPs, logs) to any task without a worker lease. REST
  `POST /api/tasks/{id}/attachments?name&role&worker_readable` takes the raw body
  (same name rules, same `ARGUS_ARTIFACT_MAX_BYTES` limit and streaming as the
  worker upload); MCP `attach_artifact(task_id, name, content | content_base64,
  media_type?, role?, share_with_workers?)` wraps it and is listed to managers
  only. The tool checks the size before it encodes `content` or decodes
  `content_base64` (more characters than the limit, or more base64 than the limit
  can decode to, is `413 too_large` with no bytes staged), rejects invalid base64
  or text that is not valid UTF-8, and never echoes content in an error. It
  returns the artifact (id, name, media type, size, SHA-256), never its bytes;
  there is no host-path parameter. Attachments are
  stored at `tasks/{id}/0/{name}` (attempt 0 is the task-level pseudo attempt, so
  a duplicate name is `409 artifact_exists` and never overwrites), do not count
  against the agent quota, and are capped per task by
  `ARGUS_ATTACHMENT_MAX_PER_TASK` (default 50, `400 attachment_limit`). Rows carry
  `source: attachment` and `attached_by` (`orchestrator:<id>` or `admin:<label>`,
  never `agent:…`); worker rows are `source: worker` with `attached_by` null.
  By default attachments are readable by orchestrators and admins only: workers
  get `403 attachment_scope` on get, content, text and verify, do not see them in
  `GET /tasks/{id}/artifacts`, and cannot list them in `result.artifacts`. An
  attachment made with `worker_readable=true` (MCP `share_with_workers=true`;
  default false, fixed at attach time, returned as `worker_readable`) is the
  exception: any worker holding a lease grant on that task (the task read rule)
  may list, get, read and verify it, whichever attempt it holds. That is how an
  orchestrator hands input to a later attempt or another worker. Workers on other
  tasks still get `403 not_leased`, workers still cannot attach, a shared
  attachment still cannot be listed in `result.artifacts`, and the
  `task.attachment` event stays hidden from workers. The
  existing read, `/content`, `/text` and `/verify` endpoints serve them. The
  `task.attachment` event records only `{source, worker_readable}` and the actor: no id,
  name, size or hash, so the feed never discloses evidence names or digests. Read
  the artifact for those. The dashboard
  shows name, size, media type and source for every artifact with a download.
- **Task inputs** ([task inputs](task-inputs.spec.md)): the attach route also
  takes `expected_size` and `expected_sha256`; a difference from the received
  bytes is `422 integrity_mismatch` with nothing stored (MCP `attach_artifact`
  takes `expected_sha256`). MCP content is for small text: anything a model would
  transcribe is uploaded by `scripts/attach_artifact.py`, which streams the file,
  re-verifies it and is safe to retry. `GET /api/tasks/{id}/inputs` (MCP
  `list_task_inputs`, managers) lists the shared attachments with their receipts
  and, for managers, the count of unshared ones.
- **Verification:** `POST /api/artifacts/{id}/verify` → MCP
  `verify_artifact`. It re-hashes the stored file and returns
  `{ok, size, sha256, expected_size, expected_sha256}`. `ok` means the bytes are
  intact. It says nothing about whether the content is acceptable.
- **Answers:** `answer_decision` gains an optional `request_id`. A retry that
  carries the same `request_id`, actor, choice and text after success returns
  the stored decision with `replayed: true` instead of `409 decision_not_open`.
  Any other difference stays a 409: another choice, text, caller or request id,
  no request id, or a decision that was cancelled rather than answered. The
  request id (≤200 characters) is stored on the decision.
  `answer_decisions([{decision_id, choice, text, request_id}])` (≤20) answers
  each item in its own write transaction and returns one compact
  `{decision_id, ok, replayed, subject_type, subject_id, answer_choice,
  decided_at}` or `{decision_id, ok: false, error}` per item, in order. It does
  not repeat the decision's question; `get_decision` reads it in full. REST serves it as
  `POST /api/decisions/answers`; a malformed or oversized batch is a 422 as a
  whole, and an item's domain error (`{status, code, message}`) fails only it.
- **Unblock and retry** are exposed as MCP `unblock_task` and `retry_task`
  (which takes the field overrides of [task edit](task-edit.spec.md) 3.11);
  `release_task(task_id, reason, attempt?)` requeues a claimed task without
  counting an attempt ([worker lifecycle](worker-lifecycle.spec.md) 3.3).
  `force_accept_task(task_id, reason, expected_version?)` is the owner-authorized
  "Accept and close": it ends a non-terminal task as `succeeded` with the
  `force_accepted` disposition and writes nothing to the forge ([task
  deliverable](task-deliverable.spec.md) 3.10.1).

## 3.2f Orchestrator reads and routine template patch

Four additions for an orchestrator that must see live work, find lost work and
change many routines without reading the whole fleet. Every read is bounded and
read-only; none changes task lifecycle, leases or review.

- **`get_queue(project?, states?)`** (manager scope; REST `GET /api/tasks/queue`,
  `state` repeated). Covers only `blocked`, `claimed`, `ready`, `in_review` and
  `awaiting_approval` tasks that are not archived: never finished, failed,
  cancelled or pending ones. Each row has the full task `id`, `project`, `state`,
  `attempt`, `failures`, `max_attempts`, `block_reason` (cut to 160 characters),
  `title` (cut to 120) and, when the task has an open decision, `decision {id
  (the full id `answer_decision` takes), kind, question (cut to 300)}`. With
  several open decisions the oldest is shown. The answer also carries
  `totals_by_state` over every match, and at most 200 rows (oldest first), then
  `truncated: true`. Fifty active tasks stay under 20 KB.
- **`get_task_recovery(task_id)`** (manager scope; REST `GET
  /api/tasks/{id}/recovery`). Per attempt (at most 50): `agent_id`,
  `instance_id`, and the newest workspace-cleanup ledger rows for that instance
  (at most 5: `status`, `reason`, `archive_path`) with the archive summary
  per repo: `branch`, `head`, `local_commits`, `has_wip`, `staged_count`,
  `unstaged_count`, `untracked_count` and the stored files `{name, bytes, sha256,
  verified}`. `verified` is true only when the file's size and SHA-256 match
  the manifest, re-hashed on every read; the archive's `verified` is true when
  every file is. A row without an archive has `archive: null`. The archive is
  read only when its path resolves under `workspace_cleanup_archive_root`
  (otherwise `problem: outside_archive_root`); a manifest over 4 MB, unreadable
  or malformed gives `verified: false` and a `problem`. The task's other
  artifacts (at most 100, not the `policy_snapshot` ones) come as `{name, attempt,
  role, size, sha256}`. It never returns file bytes, and strings pass the
  standard redaction. An unknown task is `404`.
- **`list_workspace_preservations(task_id)`** (manager scope; REST `GET
  /api/tasks/{id}/workspace-preservations`) and **`preserve_task_workspace(task_id,
  attempt, source_instance_id?)`** (admin scope only; REST `POST` on the same
  path). They are not `get_task_recovery`: they list and create the node-local
  task-workspace preservations of [task workspace
  recovery](task-workspace-recovery.spec.md). List returns the verified
  preservations newest first: `preservation_id`, `verified`, `attempt`,
  `agent_id`, `source_instance_id`, `preserved_at`, `has_wip`, `branch`. Preserve
  returns `task_id`, `preservation_id`, `attempt`, `source_instance_id` and
  `has_wip`. Neither returns file bytes. Errors are the REST ones: `403` without
  the scope, `404` for an unknown task, `422` when the task has no nanoclaw pool
  or its pool has no `workspace_recovery_dir`. There is no restore or verify tool.
- **`patch_routine_template(project, routines, set, append_to_spec?, dry_run?,
  expected_version?)`** (admin scope only; REST `PATCH
  /api/projects/{project}/routines`). `routines` is a list of slugs or `"all"`
  (every routine of the project). `set` maps template fields (`TEMPLATE_FIELDS`)
  to values; an unknown field is `422 unknown_template_field`, and nothing is
  written. `append_to_spec` adds text to the end of each spec unless the spec
  already contains it, and cannot be combined with `set.spec`. The merged
  template is checked as a routine save by an admin is, so the
  [untrusted-content and integrations-grant rules](routines.spec.md) are
  unchanged. Only the named fields are replaced; every other stored field keeps
  its bytes. `expected_version` (a routine's `version`, its `updated_at`; one
  routine only) fails with `409 stale_version` when the routine changed. The
  patch is all or none, and each routine that changes records a
  `routine.updated` event (and `routine.integrations_granted` when the grant
  changed). The answer lists, per routine, `changed`, `spec_len_before`,
  `spec_len_after`, `changes {field, before_bytes, after_bytes}` and its
  new `version`; `dry_run: true` returns the same and writes nothing.
- **Routine read by slug.** `GET /api/projects/{project}/routines/{slug}` returns
  the same routine as `GET /api/routines/{id}` (any token that reads the
  project), and `get_routine(routine_id, project?)` uses it when `project` is
  given, so a routine the list returns can always be read one by one. A
  routine now also carries `version`.
- **`view=summary` on `get_tasks` and `get_inbox`.** See 3.1: no `models`, text
  cut to 300 characters, and `compact` and `detail` unchanged. `get_inbox` rows
  carry `question` in the summary view.

## 3.2b Model observability

`report_task_models` (agents), `get_task_models` and `get_agent_models` (any
token) wrap the model trace endpoints ([spec](model-observability.spec.md)).

## 3.2c Decision preview

A manager can see what an answer would do before giving it. `GET
/api/decisions/{id}/preview?choice&text&request_id` (MCP `preview_decision(decision_id,
choice?, text?, request_id?)`) takes the arguments `answer_decision` takes (`text` ≤10,000
characters, else 422) and answers `200` with a snapshot. Callers: the same managers as
`answer_decision` (orchestrator or admin; others get the same 403). An unknown id is 404.
It is **advisory**: the response always carries `advisory: {authorizes: false, executes:
false}`. It writes nothing (no row, event, audit entry or lease), calls no network (not the
forge) and opens a read snapshot only. It adds no parameter to the answer path.

**No drift.** The preview calls the answer path's own functions: the audience rule
(`_check_audience`), the choice and text validator, the replay test (`_same_answer`), the
mapping from a decision and answer to its effect (`effect_of`, which `_apply_answer` also
dispatches on), the task state machine (`transition`), the reviewer rule and the
moot-decision selection (`WAITS_IN`, terminal states). A change to the answer rules changes
the preview.

**Response.** Every section says where its facts come from: `provenance` is `stored` (a DB
row), `derived` (computed from stored rows by the answer path's code) or `unknown`, with
`observed_at` (the source row's timestamp; the snapshot's `now` for derived facts).
Unavailable facts are present and `"unknown"` or `"stale"`, never omitted.

- `snapshot`: `{computed_at, decision_version}`. `decision_version` is the decision's
  `decided_at` or `created_at`, plus its state; a caller compares it with a later preview
  to see that the decision moved. The answer path does not use it: it revalidates
  permissions and state in its own transaction.
- `decision`: id, kind, subject_type, subject_id, state, audience, created_at, decided_at,
  decided_by, options, requested_by (all stored).
- `question`: `{reference: {id, kind}, text, truncated, full_length, redacted}`. `text` is
  the question after the shared `redact()` helper, cut to 4,000 characters; `reference`
  is always present so a caller can read the whole item with `get_decision`.
- `proposal`: `{choice, text, request_id, valid, error, offered_option}`. `valid` is the
  answer path's validator verdict (`error` is its `code`, for example `invalid_choice`);
  `offered_option` says whether `choice` is one of `options` (`null` for free-text
  questions). With neither choice nor text, `valid` is `"unknown"` and no transition is
  computed. The echoed text is redacted and capped at 1,000 characters.
- `authorization`: `{would_allow, rule, error}`: the verdict the answer path would produce
  for this caller now (`human` audience needs an admin; `orchestrator` and `any` need an
  orchestrator or admin; a human-reviewed task needs an admin to review). It is a report, not
  a grant.
- `answer_outcome`: what the answer path would return now: `would_apply` (decision open
  and the answer valid and allowed), `replay` (not open, `request_id` given and same
  caller, choice and text: `replayed: true`), or `rejected` with `error` `{status, code}`
  (`409 decision_not_open` for an answered or cancelled decision, or `403`/`422`).
- `transition`: for an open decision with a valid proposal, `{decision: {from: open, to:
  answered, choice}, effects}`. Each effect is `{kind, detail, provenance}`: `task_state`
  (`from`/`to`, from `transition()`; `ready` after `blocked` or `in_review` is the
  requeue), `clarification_added`, `knowledge_saved` (requested via `save_to_knowledge`
  is not previewed: unknown), `decisions_cancelled` (ids, ≤20, of the other open decisions
  the move makes moot), `difficulty_escalation` (a review rejection, as `_escalation`
  computes), `knowledge_proposal` (accepted or rejected), `pool_scale` (from the decision
  payload), `routine_reenabled`. Whatever needs a write to know (for example the effect
  of a pool scale beyond its payload, or later side effects of the task becoming ready)
  is an effect of kind `unknown` with a reason. An attempt is never cancelled by an
  answer: a decision waits on a task that is not claimed.
- `task`: for a task subject, `{id, state, attempt, attempt_id, claimed_by, claimed_at,
  version}` from the task row and its latest `task_attempts` row (stored).
- `premise_checks`: `{live_forge_checked: false, checks}`. Only stored data is used: the
  task's continuation PR and commit artifacts (`head_sha`, `state`, `observed_at`) and
  its `reconciliation` entries. The premise a decision names is a `head_sha` in its
  payload or hexadecimal hashes (7 to 40 characters, not part of a hyphenated id such
  as a UUID) in its question. Heads compare by prefix either way. A SHA bound to a
  named PR (`PR 42`, `#42`, `owner/repo#42` or a PR URL) is compared only with that
  PR's stored head; another artifact at the same SHA never stands in for it, and a
  number stored for several repositories the question does not tell apart is
  `unknown`. A SHA with no PR named is a `match` only when the stored heads it
  prefixes are one commit, else `unknown`; never `stale`. Each check is
  `{subject, premise, recorded, observed_at, status}` with `status` `match`, `stale` (the
  heads differ in an observation not older than the decision, or a reconciliation
  entry records a moved head or a no-longer-merged PR) or `unknown` (no premise, no
  stored observation, an ambiguous reference, or differing heads observed before the
  decision was asked). At most 10 checks.
- `advisory`: `{authorizes: false, executes: false}`.

Lists are capped (effects 20, checks 10, cancelled ids 20); `question.text` at 4,000.
A race is expected: if another caller answers between preview and answer, the answer
returns its existing `409 decision_not_open`, and a new preview shows `answered`.

## 3.2d Delivery evidence for inbox reviews

`get_task_delivery` / `GET /api/tasks/{id}/delivery` is the bounded, read-only
projection of forge PR/head/base/mergeability, exact-head checks/statuses,
optional required gates, review evidence, and (separately) Argus checklist and
authorization ([task delivery](task-delivery.spec.md) 3.3–3.5). It is listed to
managers (REST stays task-read scoped). Inbox rows do **not** embed it: after `get_inbox`
selects a `review` (or `in_review`) row, the orchestrator calls
`get_task_delivery` for that task. Green checks do not authorize merge; merge is
not acceptance. Partial forge failures and stale head are disclosed on the
projection.

## 3.2e Task route and review deviation

`get_task_route(task_id)` (managers) is the read-only route diagnostic of [task
models](task-models.spec.md) 3.5: pins, `account_providers`, the resolved route,
the current attempt's executions and error, per-provider account status and
worker readiness, with gateway access and the executor binary `unknown` unless
an attempt reported them. Its fix is `edit_task` on the blocked task ([task
edit](task-edit.spec.md) 3.4).

`answer_decision` on a review takes `accept`, `accept_with_deviation` or
`reject`. `accept` is `409 acceptance_unmet` while acceptance items lack
evidence; `accept_with_deviation` needs the text that records the deviation
([task deliverable](task-deliverable.spec.md) 3.10). `preview_decision` reports
both.

## 3.3 P1 — fleet

- **Inspect:** `GET /api/pools/{name}/inspect` → MCP `inspect_pool(name)`
  returns the pool, its instances with their agents, and a runtime record per
  instance. Each runtime field (`image`, `image_digest`, `worker_version`,
  `capabilities`, `engine`, `executor`, `ready`) carries a `source`:
  `configured | requested | started | validated | unknown`. A fact without proof
  is `unknown`. Heartbeats prove a live process, not a working model (home spec).
  The result also carries `capability_drift` (fleet-wide): each provider with an
  `available` account for which no pool that is wanted (`desired_replicas` > 0) or
  running carries any execution capability (`nanoclaw:{role}:{adapter}:{provider}`),
  with the account names and the `missing` capability ids. Such an account can be
  leased and no worker can use it; fix it by adding a capability to a pool or scaling a
  pool that has it. Empty when nothing drifted.
  `image` is `requested` (what the instance was started with, recorded at start)
  or else the pool's `configured` image. `capabilities` are `validated` when
  active agents registered them, else `configured`. `ready` is `true`
  (`validated`) only while the instance has an active agent; otherwise it is
  `unknown`, never `false` by assumption.
- **Runtime facts come from two layered sources.** The reconciler reads the image
  digest from the target (the container's image id in Docker, the container
  status `imageID` of the Pod) in the listing it already takes before each pass,
  outside any write transaction, and stores it on the instance (`started`). Agents
  may send an optional `runtime` object (`worker_version`, `engine`, `executor`)
  on heartbeat, stored on the agent (`validated`); a heartbeat without it keeps
  the last report. One migration adds both.
  Workers that do not report stay `unknown`. A worker never vouches for its own
  image.
  MCP `get_instance(id)` and `get_instance_logs(id, tail≤500)` wrap the existing
  REST calls.
- **Safe option updates:** `PATCH /api/pools/{name}` (admin, the same as `PUT`)
  with a partial body and a required `expected_version` → MCP `update_pool`.
  Fields it does not mention are kept. Name, target and runtime cannot change
  through it (any unknown field is a 422). `env` values are write-only, and
  responses return only the keys: a PATCH merges `env`, a value sets a key and
  `null` removes it. A stale version is `409 stale_version` with the current
  version in `details`; a result that breaks a pool rule is `422 invalid_pool`.
  `update_pool` is listed to admins only.
- **Model policy:** `GET/PUT/DELETE /api/models` ([model selection](model-selection.spec.md))
  → MCP `get_model_policy` (managers; REST stays readable by any valid token), `set_model_policy(harness, implementation)` and
  `reset_model_policy` (admin only). They are thin calls to the same routes, so
  validation (422 naming the chain), the audit event and the env-wins rule are
  identical. Availability of a model at the provider is not checked.
- **Redaction:** in every pool response, on every surface, `env` comes back as
  `{key: "***"}` unless the caller is admin and asks for `reveal_env=true` over
  REST (`GET /api/pools/{name}`; anyone else gets a 403). MCP never sends that
  flag. The dashboard edits existing pools through PATCH, so it never writes a
  redacted value back.
- **Drain and recycle:** MCP `drain_agent(agent_id)` wraps the existing REST
  call. `POST /api/instances/{id}/recycle` → MCP `recycle_instance` marks the
  instance `draining`. The reconciler terminates it only once none of its agents
  holds a claimed task, then starts a replacement up to `desired_replicas`. A
  recycle never interrupts active work or a running delegate. Checkpoints stay
  the worker runtime's job. `recycle_instance(instance_id, requeue=true)`
  instead releases the instance's claimed tasks now (no attempt counted), so it
  stops on the next pass ([worker lifecycle](worker-lifecycle.spec.md) 3.5).
  Orchestrators and admins may recycle; only a
  `running` instance can be (`409 instance_not_running`), and recycling one that
  is already draining changes nothing (except that `requeue` still releases its
  tasks). The same stop rule now covers every
  draining instance, so an idle drained worker that never calls `leave` no
  longer holds its slot.
- **Bounded wait:** `GET /api/events/wait?after=<id>&wait_s≤30&subject_type&subject_id`
  → MCP `wait_for_events`. It returns the events after the cursor at once, or
  long-polls on the bus up to `wait_s`, the same pattern as `claim_task`. It
  returns `{events, next_cursor, timed_out}` with at most 100 events, oldest
  first. Without `after` it waits from the newest event. It has its own path, so
  `GET /api/events` keeps its newest-first list. REST defaults `wait_s` to 0 (a
  plain read); MCP to 20.
- **Inbox wait:** `inbox=true` on the same wait keeps only the events that add a
  row to `get_inbox` (3.2) or wake an active Automatic [goal](goals.spec.md):
  `decision.opened`, `task.dependency_failed`, `task.quiet`, `task.paused`,
  `goal.assessment_queued`, and a task transition whose `data.to` is `blocked`,
  `in_review` or `awaiting_approval`. It combines with the subject filters. An
  orchestrator's idle loop is `get_inbox` + `list_goals(needs_attention=True)` →
  work them → `wait_for_events(inbox=true)` → repeat, woken only when something
  new waits on it. Events that leave the inbox (answers, cancellations, a quiet
  claim that signals again) are not included; re-read `get_inbox` and
  `list_goals(needs_attention=True)` after waking.
- **Cursor on timeout:** when nothing matches, `next_cursor` moves to the newest
  event the wait checked, not back to `after`, so a filtered wait that idles
  does not rescan the same events on every call. Nothing is skipped: every
  event up to that cursor was already checked against the filters.

## 3.4 Discovery

- One mount at `/mcp`. A server middleware (`MCPServer.middleware`, the SDK's
  documented hook) resolves the bearer token's scope and filters the
  `tools/list` result. A missing or invalid token gets a `401 unauthorized`
  error. The SDK passes the middleware a serialized result, and tests pin that.
  If an SDK upgrade breaks the hook, the fallback is a second mount at
  `/mcp/ops`.
- Each tool declares its audience: workers (worker tokens only), managers
  (orchestrator and admin), admins (admin only), or anyone. Task-working and
  lease-reporting tools (`claim_task`, `heartbeat`, `complete_task`, `fail_task`,
  `ask_question`, `report_progress`, `append_task_log`, `report_task_models`,
  `report_execution_route`, `report_observations`, `upload_text_artifact`,
  `lease_account`, `report_account_exhausted`, `leave`) are worker-only and are
  not listed to orchestrators or admins. Workers see those worker-only tools plus
  the task, artifact, knowledge, subtask, repository and local-engine tools they
  use; manager diagnostics and routine/cost/delivery/policy reads are listed to
  managers only. Orchestrators see managers and anyone (never worker-only or
  admin-only). Admins see managers, anyone and admin-only. A test calls every
  listed tool for each scope and fails if REST refuses one on scope. Calling an
  unlisted tool still follows REST's rules. Hiding a tool is not access control.
- **Compact schemas and token budget.** At tool registration, MCP strips
  Pydantic's auto-generated JSON Schema `title` annotations and redundant
  `default: null` entries while preserving all property and `$defs` names (REST
  OpenAPI is unchanged). Tool registrations are organized by domain under
  `apps/api/src/argus_api/mcp_tools/` (`_core`, `worker`, `tasks`, `inbox`,
  `fleet`, `platform`) and re-exported by `mcp_server.py`. A unit test in
  `apps/api/tests/test_mcp.py` enforces per-role first-turn token ceilings via
  `scripts/tool_tokens.py` (31,000 orchestrator, 11,000 worker).
- The server `instructions` name the inbox journey and the fleet journey. They
  also give the fallback when a tool is missing: say which tool is missing and
  stop; do not script REST around it. The same text goes to
  `integrations/nanoclaw/README.md` for orchestrator setup.
- **Orchestrator skill.** The orchestrator's playbook (what it can, must and
  must not do with these tools) is one file in the open Agent Skills format,
  `apps/api/src/argus_api/skills/argus-orchestrator/SKILL.md`, linked from
  `skills/argus-orchestrator/` at the repo root for skill installers. The server
  serves it, unchanged, as the resource `skill://argus-orchestrator/SKILL.md`
  (`text/markdown`) and as the prompt `argus-orchestrator`, and the
  `instructions` point to it. It holds no rule REST does not enforce. A test
  fails if it names a tool that does not exist.

## 3.5 Benchmark

- `apps/api/bench/mcp_inbox.py` seeds a fixed synthetic set: 40 tasks over 3
  projects, 12 blocked with questions, 8 in review with artifacts, 4 awaiting
  approval, and 2 pool policy decisions. It then runs the inbox journey twice
  over the same expected outcome, once with the pre-spec tool set (a frozen
  script) and once with the new tools.
- The "before" side is frozen first: the journey script and a copy of the
  current tool schemas are committed before any tool changes, so later PRs
  cannot move the baseline.
- It records calls, request and response bytes, `tools/list` bytes per scope,
  cumulative context bytes and wall time. Tokens are reported as
  `bytes / 4` and labelled an estimate.
- An optional model run (same model and harness, both tool sets) is recorded by
  hand in a dated `docs/research/` note.
- The PR publishes the real numbers, including regressions such as larger
  schemas.

**Measured after step 3** (`results/after.json` against `results/before.json`,
same seed and outcome; tokens are bytes / 4):

| | Before | After | Change |
| --- | ---: | ---: | ---: |
| MCP calls | 24 | 25 | +1 |
| Ad hoc REST calls | 8 | 0 | −8 |
| Response bytes | 204,926 | 45,062 | −78% |
| `tools/list` bytes, orchestrator (tools) | 17,618 (29) | 22,812 (37) | +29% |
| `tools/list` bytes, worker (tools) | 17,618 (29) | 13,292 (21) | −25% |
| `tools/list` bytes, admin (tools) | 17,618 (29) | 16,576 (27) | −6% |
| Context bytes (est. tokens) | 227,008 (56,752) | 72,613 (18,153) | −68% |

The saving comes from summaries and server-side filters: `list_tasks` over three
states with full bodies (121 KB) and `list_decisions` (38 KB) become one inbox
page (7.8 KB) and one page of question details (6.7 KB). The cost is a larger
orchestrator schema: the 8 new tools and the wider list signatures add 5.2 KB,
paid once per session. Reviews
take three calls each (list, verify, read) instead of two REST reads, because
integrity and the `in_result` check move to the server. Read-back is one batch
call instead of ten.

**Measured after step 4** (`results/answers.json`): one `answer_decisions` call
replaces ten `answer_decision` calls, so the journey takes 16 MCP calls instead
of 25. It saves calls and round trips, not bytes: context is 76,346 bytes
(19,086 est. tokens), against 74,290 for the step 3 journey on the same tree.
Each item returns the whole decision, question included (13.4 KB for ten), and
the new tool adds 1.0 KB to the orchestrator's `tools/list` (23,825 bytes, 38
tools).

**Measured after step 6** (`results/answers-compact.json`): with compact batch
items the `answer_decisions` response drops from 13,386 to 3,580 bytes, and the
batch journey's context to 69,672 bytes (17,418 est. tokens), against 77,422 for
answering one at a time on the same tree. Against the frozen baseline (227,008)
that is −69%, in 16 calls instead of 32. The orchestrator's `tools/list` is
26,957 bytes (44 tools), `wait_for_events` included.

**Size of the step 7 reads** (`results/queue.json`, `bench/mcp_inbox.py queue`,
reads only: the answering journeys above stopped passing on main when the
acceptance gate began refusing their reviews, so they are not rerun). On the 40
task seed, in response bytes: `get_queue` 18,604 (project `alpha` alone 9,290),
`get_inbox` summary over the whole inbox 49,045, `get_tasks` summary for 20 queue
rows 21,725, and `get_task_recovery` of one task 405.

**Schema cost of step 5** (no fleet journey is benchmarked): the orchestrator's
`tools/list` grows to 26,148 bytes (43 tools, +2.3 KB), the admin's to 21,123
(34 tools, +3.5 KB with `update_pool`), and the worker's to 13,796 (+0.5 KB, the
heartbeat's `runtime`). The inbox journey is unchanged in calls; its context is
78,669 bytes, the larger `tools/list` included.

**Measured for the actionable projection** (`results/actionable.json`). On
today's tree the bench needed two fixes before it ran at all: its MCP calls now
send an allowlisted `Host`, and completed filler tasks report evidence for
their acceptance items, so they succeed instead of waiting for review. The seed
is otherwise unchanged. Method:

- *Triage* is the inbox read alone, over every project, 25 rows a page:
  `get_inbox` summary and then `view=detail`, against `view=actionable`. Calls
  and bytes come from one run. Latency is the median of 20 in-process runs
  (TestClient, no network, no `forge`), so it measures server work only.
- The *journey* is the step 4 journey. The actionable variant takes questions,
  options and authority from the rows and skips `list_decisions`. It is run
  next to `answers` on the same tree and must reach the same outcome.

| | Summary + detail | Actionable | Change |
| --- | ---: | ---: | ---: |
| Triage MCP calls | 4 | 2 | −2 |
| Triage response bytes | 245,116 | 160,304 | −35% |
| Triage median latency | 32.1 ms | 28.6 ms | −11% |
| Journey MCP calls (`answers` / `actionable`) | 16 | 15 | −1 |
| Journey inbox reads, bytes | 23,107 | 71,526 | +210% |
| Journey context bytes (est. tokens) | 120,410 (30,102) | 168,685 (42,171) | +40% |

As a REST page, the 12 alpha rows weigh 10.8 KB as a summary, 63.9 KB in
detail and 42.3 KB actionable. Each actionable block is about 2.9 KB. Its
largest parts are the spec excerpt (0.6 KB), the delivery evidence (0.4 KB,
four evidence objects even when all are unknown) and the checklist (0.3 KB).
MCP sizes are larger because the result is sent both as text and as
structured content.

- **Triage:** the projection replaces the summary-plus-detail pair. It halves
  the calls and is a third smaller than the detail view.
- **Narrow journey:** when the agent only needs the questions, it costs more.
  Summary plus question details are 23 KB, against 72 KB for the projection.
- **Schema cost:** `view=actionable` and `forge` add 613 bytes to the
  orchestrator's and the admin's `tools/list`, which is 64,812 bytes (77 tools)
  for the orchestrator. The worker's list does not change.

# 4. Open Questions

- **Worker dependency reads:** workers no longer have global task reads (see
  [worker-read-scope](worker-read-scope.spec.md)). If dependency results must be
  readable without a lease, that needs an explicit grant rule.
- **Structured summaries per artifact role:** which roles have a schema worth
  parsing into a summary. Decide once roles are in use.

# 5. Constraints

- Single process, SQLite, no new service. The bounded wait uses the
  in-process bus.
- Writes go through `Database.write()` and use `tx.now`. No target or network
  call inside a write transaction; the inspect and verify reads happen outside one.
- MCP holds no logic. Every behaviour above is tested over REST, and MCP tests
  cover forwarding, projections and errors.
- Never return credential values, auth files or raw tenant data. Return
  references and redacted values instead.
- Response caps are enforced server-side. The client cannot raise them past the
  documented maximums.

# 6. Implementation Consequences

Delivered as small PRs, in order (all done):

1. **This spec** and the index link.
2. **Baseline and discovery:** the frozen "before" benchmark (script, seed,
   schema snapshot) and the scope-filtered `tools/list`, with its measured
   saving.
3. **P0 reads:** the page envelope and projections in `tasks/service.py`
   (dashboard moved to the envelope); `GET /inbox`; batch `ids`; decision filters;
   artifact metadata, range read and verify; a migration adding the artifact
   `role`; MCP tools `get_inbox`, `get_tasks`,
   `get_decision`, `list_artifacts`, `read_artifact`, `verify_artifact`,
   `unblock_task`, `retry_task`; the "after" benchmark run.
4. **P0 answers:** a migration adding the decision `request_id`; idempotent
   replay; `answer_decisions`.
5. **P1 fleet:** a migration adding the instance image digest and the agent
   runtime; `env` redaction; `PATCH /pools` with `expected_version`;
   `inspect_pool`; the instance tools; `drain_agent`; recycle in the reconciler.
6. **P1 wait:** `GET /events?after&wait_s`, and `wait_for_events`.
7. **Actionable inbox:** `view=actionable` and `forge` on `GET /inbox` and
   `get_inbox` (`inbox_actions.py`, no migration), and the actionable benchmark
   run.

Each PR updates worker lifecycle 3.7's tool list, regenerates the OpenAPI client,
and adds tests for its part of the following:
- authorization per scope;
- totals against pages;
- cursors and `cursor_mismatch`;
- projection and truncation caps;
- idempotent replay;
- `stale_version`;
- redaction;
- REST/MCP parity.

## Verification boundary

- Commands:
  - `uv run pytest -q -p no:cacheprovider apps/api/tests/test_mcp.py apps/api/tests/test_mcp_fleet_journey.py`
  - `make bench` runs the MCP inbox journey benchmark.
  - `make tool-tokens` prints the tool text token count per role.
  - `make test` runs the whole Python and Node suite.
- Verified: unit and fake-API level only: the MCP tools, scopes and REST/MCP parity through a test client against an in-memory database. The benchmark is synthetic (TestClient, no network) and measures server work only.
- Not verified: MCP tools driven by a real orchestrator or worker model; calls over the network with real auth; any deployed or production node.
