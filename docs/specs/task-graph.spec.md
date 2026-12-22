---
status: implemented
created: 2026-11-05
updated: 2026-12-22
---

# Task graph

# 1. Purpose and Scope

A project's tasks and their [dependencies](task-dependencies.spec.md) form a
directed acyclic graph. Today it can only be read one task at a time (the
`depends_on` list on task detail). This spec adds a **graph view** on a
project: tasks as nodes, dependencies as arrows, laid out left to right in
layers, so an operator sees at a glance what is ready, what is running, and
which chains are blocked and by what.

# 2. Non-Goals

- No time axis (that would be a Gantt chart) and no durations or estimates.
- No editing by dragging edges in this version; dependencies are still edited
  through task edit (`PATCH /api/tasks/{id}`).
- No graph across projects. An edge to a task in another project is drawn as a
  stub node the caller may read, not expanded (3.1).
- No saved layout: positions are computed on every render.

# 3. Decisions Made

## 3.1 API

- `GET /api/projects/{name}/task-graph?include_done=&goal_id=` (any dashboard
  caller; workers only see tasks they leased, as on the task list; `404` for an
  unknown project, `403 project_scope` for a worker with no lease in it, and
  `403` for workers when `goal_id` is supplied) → MCP
  `get_task_graph(project, include_done?, goal_id?)`, listed to orchestrators
  and admins. Both call one service function (`tasks/graph.py`).
- Response: `nodes` (id, title, state, kind, priority, block_reason,
  `failed_dependencies`, `project`, `in_goal`) and `edges` (`{from:
  depends_on_id, to: task_id}`), read in one snapshot. When `goal_id` is set,
  the selection anchors on tasks linked to that goal and their transitive
  dependencies (ignoring the 7-day done cutoff so completed goal work remains
  visible, while preserving the 500-node cap), setting `in_goal: true` on
  goal-linked tasks and `in_goal: false` on dependency nodes outside the goal
  ([goals](goals.spec.md) §3.1). Without `goal_id`, `in_goal` is `null`.
  `failed_dependencies` lists a `pending` node's `failed` or `cancelled`
  dependencies (as in the inbox); other nodes have none. Nodes are ordered by
  `created_at`, then id; edges by `from`, then `to`.
- Selection: the project's non-archived tasks, newest first, each added with its
  dependencies inside the project (transitively), so no edge points at a missing
  node. At most 500 nodes. The first task whose dependencies do not fit in what
  is left ends the selection: it and every older task are left out, and
  `truncated` is `true`. `truncated` is `true` exactly when some selected
  candidate was left out, and `false` otherwise.
- Done cutoff: tasks `succeeded` with `updated_at` more than 7 days ago and no
  unfinished (not `succeeded`, not archived) dependent are left out unless
  `include_done=true`; they still appear when a shown task depends on them.
- Archived dependencies are not drawn: the edge is dropped, as for a dependency
  the caller may not see.
- Scope applies before anything is selected. For a worker only leased tasks are
  candidates, dependencies and dependents it did not lease are ignored (not
  named in `failed_dependencies`, not counted by the done cutoff), and their
  edges are dropped.
- A dependency in another project is a **stub node** (it counts toward the 500
  and is not expanded): `project` names its project, `failed_dependencies` is
  empty and `block_reason` is `null`. A foreign task the caller may not read is
  not emitted at all, with no edge, so its id, title and state never leave the
  API.

## 3.2 Dashboard

- A **Graph** tab on the project page (`#projects/<slug>/graph`, beside Overview
  and Task defaults; [dashboard navigation](dashboard-navigation.spec.md)), with
  an option to include older completed tasks (`include_done`).
- Show all loaded tasks initially. Operators can isolate active tasks or toggle
  active, completed, failed and cancelled groups independently. Counts reflect
  the loaded graph. Filtering removes incident edges and recalculates the
  layout without inventing dependencies. Stuck warnings use the original data.
- Drag the background or scroll to pan. Zoom controls change the scale and
  Reset view restores the top left at normal size. Filter changes return to
  the top left. Live updates preserve the view.
- Each column follows the longest visible dependency chain from left to right.
  Running, ready and review tasks precede waiting work, then failed tasks,
  completed tasks and cancellations. Within each group, three barycenter sweeps
  reduce edge crossings. Nodes are colored by state. A `pending`
  node with a failed or cancelled dependency is marked stuck, matching the inbox
  (task dependencies 3.2); a stub of another project has a dashed border.
- **Ready frontier**: `ready` nodes are outlined, as the next work to run.
- Clicking a node opens task detail (`#tasks/<id>`); hovering or focusing one
  highlights its ancestors and descendants and dims the rest.
- It refreshes on the task live events the dashboard already receives
  (`useLiveData`); no new event type, no polling. A `truncated` graph says so.

# 4. Open Questions

- Whether to show the critical path. Without durations it is the longest
  unfinished chain by count; decide once operators ask for it.
- Whether subtasks (`parent_id`) are grouped into their parent's box.

# 5. Constraints

- Read-only: one snapshot, no write transaction, no new table or migration.
- Bounded response (500 nodes) so a large project cannot stall the API.
- The dashboard reads the graph through the API only.

# 6. Implementation Consequences

Built in one PR:

1. This spec is `implemented`; task dependencies links to it.
2. `tasks/graph.py` (service function and route), the MCP tool, and `make
   openapi`.
3. The Graph tab and its layering helper (`taskGraph.ts`).
4. Tests: closure over dependencies, the 500-node cap and `truncated`, no
   dangling edge, ordering, the done-task cutoff, `include_done` and archive,
   cross-project stubs without leaks, worker scope, MCP forwarding, and the
   layering helper. The look is checked with a screenshot.

## Verification boundary

- Commands: `uv run pytest -q -p no:cacheprovider apps/api/tests/test_task_graph.py`; `make test` also runs `apps/dashboard/src/taskGraph.test.ts` and `apps/dashboard/src/views/ProjectGraph.test.tsx`.
- Verified: unit and fake-API level against a test database, plus dashboard helper and component tests under jsdom.
- Manual Chromium checks with simulated data cover desktop and mobile layout,
  filtering, panning, zoom, reset and navigation. Production remains unverified.
