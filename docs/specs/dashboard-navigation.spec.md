---
status: implemented
created: 2026-11-04
updated: 2026-12-31
---

# Dashboard navigation

# 1. Purpose and Scope

The dashboard's main menu is short enough to read at a glance. Pages that belong
together share one menu entry and switch between each other with tabs at the top of
the page. On a phone the everyday pages are tabs at the bottom of the screen.

# 2. Non-Goals

- Page content belongs to its own spec, including [Today](home.spec.md) and
  the project Specs tab ([project specs](project-specs.spec.md)).
- No separate top bar on desktop. The menu replaces it.
  Search is the [command palette](command-palette.spec.md), opened from a button above
  the menu entries.
- No breaking of links: every existing hash (`#setup/accounts`, `#workers/pools`, the
  legacy single-word ones) keeps opening the same page.

# 3. Decisions Made

- **Today** opens the work queue at `#dashboard`. Chat follows it when the
  orchestrator is enabled, then Tasks, Inbox, Projects, Knowledge, Routines,
  Workers and Setup. Tasks and Inbox keep their counts. There is
  no "More" section.
- **Workers** groups Agents, Pools and Fleet. **Setup** groups Settings, Accounts,
  [Integrations](integrations.spec.md), Engines, Cost and Events. The menu entry is
  current on any of its tabs and links to
  the group's first tab (`#workers` opens Agents, `#setup` opens Settings).
- **Tabs** are links (`#group/tab`) in a `nav` above the page, the current one marked
  `aria-current="page"`; they are not a client-side switch, so back/forward, reload
  and shared links keep working.
- **Sign out** is the last item of the menu column, under the server status box. The
  Inbox bell and the "Live" label are gone: the Inbox entry carries the count, and
  the live status bar at the foot of the page shows the connection.
- **Tablets** (961 to 1100 px): the menu is one row across the top, brand first, then
  Search, the scrollable menu entries, the theme picker and Sign out.
- **Phones and small tablets** (960 px and below): a bar across the top holds the brand
  alongside Search and the theme picker. A bottom bar holds Today, Tasks, Inbox, Chat
  (Workers when the orchestrator is off) and **More**. More opens a sheet with every
  other entry, the server status box and Sign out; it is marked current on their pages.
  A choice, a tap outside or Escape closes it.
- **Below 1100 px** the page scrolls as one. The workers and goals rail shows only on
  Today, under its content; elsewhere it would push every page down.
- **At 960 px and below** the [live status strip](live-work.spec.md) appears
  when the connection drops or a merge queue is not idle. Events remain under Setup.
- **Projects** lists each project as one link with its open task count and
  the number of those tasks that are blocked. Global shows its knowledge
  page count. Repository and Git author controls live inside the project.
  The list opens a project at `#projects/<slug>` and its tabs at
  `#projects/<slug>/<tab>` (Overview, Specs, Goals, Tasks, Graph, Merge queue,
  Settings, Task defaults: [project specs](project-specs.spec.md),
  [goals](goals.spec.md), [task defaults](task-defaults.spec.md) 3.7,
  [task graph](task-graph.spec.md) 3.2, [merge queue](merge-queue.spec.md) 3.6). Specs open at
  `#projects/<slug>/specs` (with a selected preview at `?path=<repository-path>`).
  Goals open at
  `#projects/<slug>/goals` (with detail at `#projects/<slug>/goals/<id>` and new
  drafts at `#projects/<slug>/goals?new=1`), and the Graph tab accepts
  `?goal_id=<id>` to focus on one goal's work. The Tasks tab is the task board
  filtered to that project (new tasks default to it); the Settings tab is that
  project's settings scope without the scope picker. Settings opens a project's
  scope at `#setup/settings/<slug>`.
- **Unsaved edits** hold navigation: a hash change away from a form with unsaved
  edits asks first, and "no" puts the old hash back.
- Every entry has its own icon.
- **The wordmark** opens Today, the same page as an empty or invalid hash.
- The worker rail starts compact and remembers explicit expand and collapse
  choices. The theme picker stays available at every width. The login screen's stays
  plain text.
- **Tasks** places the result limit beside the title when space allows. The
  toolbar wraps on narrow screens. Populated columns share the available
  width up to a readable maximum. Empty and collapsed columns stay compact.
  When the columns cannot fit, the board scrolls horizontally within the page.
- **A hash may carry a query string** (`#tasks?state=failed&q=retry`, the Tasks board state filter and search of
  [task discovery](task-discovery.spec.md) §3.5). Routing, `isCurrent` and the
  default-hash rewrite look only at the part before `?`.

# 4. Open Questions

- Whether Routines belongs under Setup. It stays top level while it is an
  everyday page.

# 5. Constraints

Dashboard routing here; the specs listing wire API is specified in
[project specs](project-specs.spec.md). No schema change. English copy. Tests do
not sleep or poll.

# 6. Implementation Consequences

`App.tsx` (menu, sign out, `isCurrent`, tab bar), `unsaved.ts` (the hash and the
unsaved-edits guard) and the layout and tab styles in `styles.css`.

## Verification boundary

- Commands: `pnpm --filter @argus/dashboard test`,
  `pnpm --filter @argus/dashboard typecheck`, `python3 scripts/validate_docs.py`.
- Verified in a browser at desktop width, 900 px and 360 px.
- Not verified: touch devices.
