---
status: implemented
created: 2026-12-24
updated: 2026-12-31
---

# Dashboard visual design

# 1. Purpose and Scope

How the dashboard looks and why: colour, surfaces, type, corners, controls and
focus. It covers every page, because they share one stylesheet
(`apps/dashboard/src/styles.css`). What each page shows belongs to that page's spec.

# 2. Non-Goals

- No server-side theme preference or theme editor.
- No component library, CSS framework, web font or other new dependency.

# 3. Decisions Made

- **Appearance.** System follows the device, including live changes. Light uses
  white and cool grey surfaces with dark text. Dark keeps the navy palette.
  The login page and navigation offer the same choice. Save it in browser
  storage when available. Keep terminal output dark for ANSI colours.
- **Task detail.** Lead with state, activity and delivery. Keep the result
  summary and artifacts near the top, with structured output and execution
  metadata behind disclosures. Keep errors, prerequisites and actions visible.
- **Tokens hold every value.** Colours, font sizes and corner radii are custom
  properties in the `:root` theme blocks. A rule outside it uses a token, never a literal
  colour or a pixel or `rem` font size. Sizes relative to the parent (`em`,
  `inherit`) are allowed.
- **Colour means state.** Green is healthy or done, amber needs attention, red is
  failed or destructive, blue is running or interactive, and purple is in review.
  A state has the same colour in every place it appears. Decoration is neutral: a
  summary card's icon has no colour of its own. The exceptions are the wordmark,
  engine marks and terminal output.
- **Ready is neutral.** A ready task waits its turn; nothing has succeeded yet.
- **Three surfaces.** The page, menu, workers rail and status bar use `--bg`; cards
  and board columns use `--surface`; items raised inside them use `--surface-2`.
  Cards and columns are told apart by surface, not by a border. A shadow belongs only
  to something that floats over the page.
- **A filled pill is a state.** Project, worker, model, attempt, lease and time are
  plain text. A board card does not repeat a state that its column already names
  (Ready, In review), and shows no progress ring until there is progress.
- **Board cards are short.** Under its title a card shows a small neutral icon for
  its deliverable (the tooltip names it), project, kind, priority and attempt, then
  any state or review pill, then one line for worker and models, where a long name is
  cut and its tooltip has the rest. Last comes what the task did, with a short age
  ("41s"). The lease is in the task panel, not on the card. All six columns fit at
  1440 px with the menu and workers rail open.
- **Attention carries the outline.** On Home, "Needs attention" comes before the
  totals. Its outline follows its most severe item: red for critical, amber for
  attention, none otherwise.
- **Type sizes.** 11, 12, 13, 14, 16, 20 and 24 px. 14 is body text and 11 is only
  for labels and counts. The wordmark and the chat greeting are display text and
  have their own sizes.
- **Three corners.** 4 px for marks and bars, 6 px for controls and rows, 10 px for
  cards and panels. Full rounding is for pills, dots and round icon buttons. Chat
  bubbles and the composer keep their own shape.
- **One button shape.** Compact buttons are smaller, not rounder. Primary buttons
  are flat, and get darker on hover.
- **Contrast.** Text has at least 4.5:1 against its surface, except disabled controls.
- **Focus.** Every focusable control shows a 2 px accent outline on
  `:focus-visible`. The chat composer turns its border accent instead: its text area
  has no edge of its own, and it has focus whenever the page opens.

- **Phones** (720 px and below). Nothing is cut off or needs sideways scrolling except
  wide tables, graphs and terminal output, which scroll inside their own box.
  - Board columns stack in one page, and Done starts collapsed.
  - Events are two-line rows instead of table columns.
  - Header actions wrap under the title. A task's title takes as many lines as it
    needs, with its actions below it.
- **Touch** (`pointer: coarse`). Buttons, tabs, menu entries and form controls are at
  least 40 px high, and form text is 16 px, because iOS zooms the page on smaller text.

# 4. Open Questions

None.

# 5. Constraints

Dashboard only; no API, schema or wire change, and every engine looks the same.
Layouts work from 360 px to 1440 px. Motion stops under `prefers-reduced-motion`,
and what the motion was drawing stays visible.

# 6. Implementation Consequences

`apps/dashboard/src/styles.css` holds the tokens and rules. `styles.test.ts` rejects
literal colours and font sizes outside `:root` and checks the contrast of the main
text and button pairs. `index.html` declares one `theme-color`, initially matching the dark
[web manifest](dashboard-pwa.spec.md). The running app tracks the current background. [Home](home.spec.md) and
the [working indicator](dashboard-working.spec.md) own their content and motion.

## Verification boundary

- Commands: `pnpm --filter @argus/dashboard test`,
  `pnpm --filter @argus/dashboard typecheck`, `python3 scripts/check_specs.py`.
- Verified in a browser with sample data, at desktop and phone widths.
- Not verified: a screen reader, or a browser other than Chromium.
