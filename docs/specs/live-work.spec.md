---
status: implemented
created: 2026-10-19
updated: 2026-12-31
---

# Live work

# 1. Purpose and Scope

A person watching the dashboard should see what an agent is doing while it does
it, not only when its task changes state. This spec adds two views built on data
Argus already has:

1. **Task activity.** The task drawer opens with the current attempt's progress:
   the latest note and percent, how long ago it came, and the notes of this
   attempt as a feed. It updates from the live event stream.
2. **Agent drawer.** Opened from the Agents tab or from a task's assignee, it shows
   the agent (state, heartbeat, runtime, capabilities, instance), the task it
   holds with the same activity, and that task's live log (harness and delegate
   output). When it holds no task but runs on a pool instance, the container
   output tail is shown instead.

The sources are:

- Progress notes (`task.progress` events, [worker lifecycle](worker-lifecycle.spec.md)),
  at most one per task every 10 s. They are the agent's own account of its work.
- `GET /api/instances/{id}/logs`, read live from the target and never stored
  ([MCP operations](mcp-operations.spec.md) 3.3).
- A new `assignee` filter on `GET /api/tasks` (and MCP `list_tasks`) to find the
  task an agent holds.

# 2. Non-Goals

- No transcript or tool-call stream from the agent into Argus, and nothing new
  stored: no table, no log capture, no upload path. A full transcript, if ever
  wanted, is a task artifact uploaded at the end, in its own spec.
- No change to the progress rate limit.
- No log streaming (follow) endpoint: the drawer re-reads the tail.
- No logs for agents without an instance (workers started outside a pool); the
  drawer says so.
- No change to what the worker logs: lifecycle lines (claims, sessions, warnings), not the
  agent's own output.

# 3. Decisions Made

## 3.1 Task activity

- Shown at the top of the task drawer while the task is `claimed`, and for any
  task whose current attempt sent a note.
- The header is the latest `progress_message`, a bar for `progress_percent`, and
  "updated N s ago" counted on a one-second clock, so a silent agent is visible as
  one whose last note keeps ageing. The lease expiry is next to it.
- The feed lists the `task.progress` events of the current attempt, newest first,
  from the events the drawer already reads (the latest 50 for the task); the
  stream refetches them when a new one arrives.
- **Attempt selection.** In the task view the feed and the Live panel follow the
  one shared attempt selection of [task changes](task-changes.spec.md) 3.7,
  which also drives the Changes panel. It defaults to the current attempt and
  then behaves as above, reconnect and backfill included. Choosing a prior
  attempt shows that attempt's own rows only: its `task.progress` notes from the
  events already read, and its log tail from `GET /api/tasks/{id}/log?attempt=`.
  Rows of different attempts are never mixed, and `seq` is read per attempt and
  never merged across attempts: switching attempts discards the lines held and
  reads the chosen attempt afresh. A prior attempt is read once, with no
  stream-driven refresh. An attempt with no rows shows an explicit empty state
  ("No output yet.", "No progress notes for this attempt."), never another
  attempt's rows. The header (latest note, bar, lease) describes the current
  attempt and is hidden while a prior one is selected.

## 3.2 Agent drawer

- Opens from the agent's name on the Agents tab and from the assignee in the task
  drawer (it stacks over it).
- Facts: role, state, last heartbeat (on the one-second clock), runtime
  (`worker_version`, `engine`, `executor`, as reported), capabilities, instance.
  The Drain action stays on the table.
- Current work: `GET /api/tasks?assignee={id}&state=claimed`, each with its title
  and the activity of 3.1.
- Live stream: when the agent holds a claimed task, the same **Live** panel as
  the task view ([task live log](task-live-log.spec.md) 3.6) for that attempt —
  that is the harness and delegate output, not container stdout.
- Container output (fallback): when the agent holds no task but has an
  `instance_id`, the last 200 lines of `GET /api/instances/{id}/logs`, re-read
  every few seconds while the drawer/panel is open and not paused, kept scrolled
  to the end unless the reader scrolled up. A failure (target unreachable, not
  permitted) shows its message in place and keeps retrying. Closing stops the
  reads. This is lifecycle lines only (claims,
  sessions, warnings), not the agent's own stream.

## 3.3 `assignee` filter

- `GET /api/tasks?assignee={agent_id}` lists the tasks that agent holds now. An
  assignee exists only while a task is `claimed`, so earlier attempts are not
  included. It combines with the other filters and is bound into the cursor like
  them. MCP `list_tasks` forwards it.

## 3.4 Live status bar

- A one-line bar fixed at the bottom of the dashboard shell (full width, under
  the main column and the workers rail). Small screens hide a healthy, idle bar.
- Collapsed it shows the event-stream status (`live` / `connecting` /
  `offline`) and the **latest** event from the shared SSE feed: relative time,
  kind, short subject id, and a one-line description. Worker activity and
  general events both appear; transient `task.log`, `task.changes`, and
  `task.cost` are ignored (same filter as the Events tab). Cost updates refresh
  the task's cost view without displacing useful activity in the strip or
  adding empty cost rows to the expanded feed.
- The strip also carries compact facts from the shell's existing
  `/api/system` and `/api/overview` loads (no new fetch or endpoint): the
  failing or degraded readiness check names, `claims refused` while disk-guard
  admission is refused, claimed and ready task counts, the oldest ready
  task's age once it reaches 15 minutes, and open decisions when any are open.
  A fact is absent while its source is loading or its value is unremarkable,
  so a healthy quiet node shows none of them. Log-only signals (slow writes,
  claim-miss reasons, proxy refusals) stay out: they are process-log facts
  under [logging](logging.spec.md), not dashboard data.
- Beside the strip, a link shows each project's [merge queue](merge-queue.spec.md) (3.6)
  from `GET /api/merge-queues`. Enabled queues appear in this order — halted,
  approved work outside the queue, running or waiting, then idle. Keep project
  order within each group. Opening a queue closes the expanded feed.
- On phones the bar stays visible while any queue is busy or needs attention.
  A compact bar shows the highest-priority queue and a count of the others.
  The count expands the feed and all queue links. Reserve space above the tab
  bar so the strip does not cover chat or the install prompt.
- On load it seeds from `GET /api/events`. While quiet it shows "Waiting for
  events…".
- Clicking the bar expands it to half the viewport height, animating upward
  from the bottom. The expanded panel lists recent non-transient events
  (newest first) in a scrollable feed and links to `#events` for the full tab.
  Click the strip again or press Escape to collapse. No new API or table.

## 3.5 Task history window

- The task detail's **History** lists the events of the task (`subject_id` =
  the task) from `GET /api/events?subject_id={id}&limit=50`, newest first. The
  API returns no total, so the page is the only bound.
- **No silent omission.** When the page holds 50 events, the History section
  shows the line "Only the newest 50 events are shown. Older events are not
  listed." above the table. A shorter page shows no such line, because it is the
  whole history.
- Events from earlier attempts are part of the same task history, so a prior
  attempt's entries show here while they are inside the newest 50. Scoping
  History to the attempt selected in the shared attempt strip (task-detail
  gap 3) is a later change; this window is the fallback until it lands.
- Artifacts and Models come from their own endpoints and are not part of this
  window.

## 3.6 Workers rail

- The rail lists **active** workers only (`role` worker, `state` active).
  Draining workers and recently ended ones (lost/gone) are not shown; the
  summary counts active workers with busy, paused and quiet subsets. An empty
  rail reads "None active".
- Each rail card carries, under the worker name, a project chip for the project
  of the task it currently holds — linking to that project's task graph
  (`#projects/<slug>/graph`) without opening the worker panel — and a
  provider/model chip for its latest model run (delegate layer first; observed
  model, else configured or requested, marked when only configured). Both
  chips are absent while the worker holds no task and has reported no run. The
  data is the derived `current_project`/`provider`/`model` fields on the shared
  `GET /api/agents` read ([worker lifecycle](worker-lifecycle.spec.md) 3.4); no
  extra fetch.
- Clicking the card's main row opens the worker panel (3.2); the collapsed rail
  shows state icons for the same active workers.

## 3.7 Goal tray

- The rail ends with a tray of the [goals](goals.spec.md) under way (`active`,
  `paused`, or a draft whose criteria review is running, ready or failed) in
  every project, read from `GET /api/goals`. It reloads on goal and
  decision events and on linked task transitions.
- Each row shows the title, project, criteria by status, verified count and one
  status label, and opens the goal's detail page. A goal that needs a person
  (blocked, paused, out of cycles, evidence or reviewed criteria to check) comes first and also
  shows its next action; then goals ready to complete, then those moving on
  their own, then idle ones.
- The tray takes at most half the rail and scrolls. The collapsed rail shows the
  verified count in the status color. Without a goal under way there is no tray;
  other drafts and closed goals appear only in the project's Goals tab.

# 4. Open Questions

- Whether the worker should send a progress note when the agent starts a tool or a
  delegated executor, so the feed shows activity between replies. Decide after
  watching real runs with this view.
- Whether the log panel should offer a larger tail. (A download of the visible
  excerpt is decided: [task live log](task-live-log.spec.md) 3.6.)

# 5. Constraints

- Dashboard talks to the API only. No new write path, table or migration.
- Overhead only while someone watches: the stream already exists, and log reads
  happen only with an agent drawer open (one target call per 5 s per open drawer).
- Logs keep the existing scope (managers and admins); the drawer does not widen it.

# 6. Implementation Consequences

One PR:

1. This spec and its index link.
2. `assignee` on the task list (REST, MCP) with a test.
3. Dashboard: a shared activity component, the task drawer using it, the agent
   drawer (facts, current work, log panel), the entry points, and the live
   status bar (3.4). Tests for the activity feed (current attempt only), the
   agent drawer's work and log polling (stops when closed), the
   missing-instance message, and the status bar's filter and seed.

## Verification boundary

- Commands:
  - `uv run pytest -q -p no:cacheprovider apps/api/tests/test_tasks_api.py apps/api/tests/test_kinds_progress.py`
  - `pnpm --dir apps/dashboard test` (includes `live.test.tsx`, `views/AgentDetail.test.tsx` and `views/LiveStatusBar.test.tsx`)
  - `make test` runs the whole Python and Node suite.
- Verified: unit and fake-API level only: the task and progress reads against an in-memory database and a test client; the activity feed, agent drawer and status bar in jsdom tests with a fake event source.
- Not verified: live behaviour against a running fleet and the real SSE feed; the drawer and status bar in a real browser; any deployed or production node.
