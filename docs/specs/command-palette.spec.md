---
status: implemented
created: 2026-12-25
updated: 2026-12-25
---

# Command palette and shortcuts

# 1. Purpose and Scope

One place to reach any page, project, worker or task from the keyboard, plus letter
shortcuts for the pages opened most. It covers the palette, its search and the global
shortcuts of the dashboard.

# 2. Non-Goals

- No new API, MCP tool or schema: it reads what the pages already read.
- No changes to a task, worker or project from the palette. It opens the place where
  that is done.
- No fuzzy matching, ranking service, recent items or custom key bindings.
- No search of knowledge pages, goals, events or archived tasks.

# 3. Decisions Made

## 3.1 Opening and closing

- **Ctrl+K** opens and closes it, or **⌘K** on Apple devices, where Ctrl+K already
  edits text. It works while typing in a field. The menu also has a **Search** button,
  which shows the shortcut; on narrow screens it is an icon.
- Nothing opens over another dialog, and the letter shortcuts are off under one.
- Escape, the shortcut again or a click outside closes it and returns focus to where
  it was. Escape closes only the palette, not the panel behind it.

## 3.2 What it lists

Groups always come in this order, so a late answer never moves a row above it:

1. **Pages**: every menu entry and every Workers and Setup tab. Chat is listed only
   with the orchestrator on, as in the menu.
2. **Actions**: New task, turning letter shortcuts on or off, and Sign out.
3. **Projects**, by name or slug.
4. **Workers** that have not ended, by name. Choosing one opens its panel.
5. **Tasks**.

With nothing typed it shows the menu entries and Actions. Otherwise a row matches when its text
contains every typed word, ignoring case; rows that start with the text come first,
then rows with a word that starts with it. Projects and Workers show at most six rows.

## 3.3 Tasks

- From two characters on, the text goes to the server search of
  [task discovery](task-discovery.spec.md) §3.1 (title and spec, literal), 150 ms after
  the last key. A newer text cancels the older request, and an answer is shown only for
  the text now in the field.
- It shows the eight newest matches with their state. When there are more, a last row
  opens the board with that search.
- A full task id finds that task.
- Searching, no match and a failed search each say so. A failed search never reads as
  "no match", and the other groups keep working.

## 3.4 Going there

- Every page, project and task opens through its hash, so back, reload and the
  unsaved-edits guard of [navigation](dashboard-navigation.spec.md) keep working.
  Choosing the page already open closes the worker or task panel covering it.
- **New task** is `#tasks?new=1`; closing the form returns to `#tasks`.

## 3.5 Letter shortcuts

- **G then a letter**, within 1.5 seconds: C Chat, D Dashboard, T Tasks, I Inbox,
  P Projects, K Knowledge, R Routines, W Workers, S Setup. **N** opens New task.
- They do nothing while typing in a field, with a modifier held, or under a dialog.
- The palette shows each shortcut beside its row; there is no separate help page.
- They can be turned off from the palette, because letter keys get in the way of speech
  input. The choice is kept in this browser. Ctrl+K always works.

## 3.6 Keyboard and assistive technology

The field keeps focus and is a `combobox` over a `listbox`: Up and Down move and wrap,
Home and End stay in the text, Enter opens. The active row is announced through
`aria-activedescendant`.

# 4. Open Questions

- Whether goals and knowledge pages belong in the results.

# 5. Constraints

Dashboard only, no new dependency, every engine alike. The look follows
[visual design](dashboard-visual.spec.md). Projects are read when the palette opens;
nothing is fetched while it is closed.

# 6. Implementation Consequences

`pages.ts` holds the page names and jump letters shared by routing and the palette;
`palette.ts` the matching and key handling; `Palette.tsx` the dialog. `App.tsx` owns
opening and navigation, and `Tasks.tsx` takes `#tasks?new=1`.

## Verification boundary

- Commands: `pnpm --filter @argus/dashboard test`,
  `pnpm --filter @argus/dashboard typecheck`, `python3 scripts/check_specs.py`.
- Verified in Chromium with sample data, at desktop and phone widths.
- Not verified: a screen reader, an Apple keyboard, or another browser.
