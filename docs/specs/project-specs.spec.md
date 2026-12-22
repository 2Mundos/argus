---
status: implemented
created: 2026-12-22
updated: 2026-12-22
---

# Project specs browser

# 1. Purpose and Scope

An operator looking at a project should be able to browse the Markdown specs
in its repository and turn one into an active [goal](goals.spec.md) without
typing a repository path from memory. The Specs tab lists the project's
Markdown files at a ref, previews a selected spec pinned to its commit, and
starts a goal from the deterministically extracted criteria after the
operator confirms the execution mode.

# 2. Non-Goals

- No local clone or checkout on the API node: listing and reading go through
  the project's forge integration, like the existing spec preview.
- No editing of repository specs, and no requirement that a project use
  Argus's spec template or `docs/specs/` layout; any Markdown file counts.
- No silent activation: criteria, execution mode and (for Automatic) the
  cycle budget are confirmed in the browser before a goal is created.
- No specs on the `global` project, matching goals.

# 3. Decisions Made

## 3.1 List Markdown files through the forge

**Specs** is a tab on each non-`global` project at
`#projects/<slug>/specs`, with a selected preview at
`#projects/<slug>/specs?path=<repository-path>`. `GET
/api/projects/{slug}/specs?ref=` (admin and orchestrator only; workers get
`403`) resolves the ref — the repository's default branch when omitted — to a
commit and reads the recursive git tree through `PrChecker`, the bounded
forge client behind the goal spec preview, outside any write transaction.
Only regular-file blobs whose paths pass the same validation as the spec
preview (`validate_spec_path`) are returned.

`*.spec.md` files sort before other Markdown, then by path. The response
carries the resolved commit, each file's path and size when the forge
reports one, and the open or draft goals already started from that path, so
the list shows what is already being pursued. The listing is capped (500
Markdown files); when the forge truncates its tree response or the cap
binds, the response says `truncated: true` instead of implying completeness.

A project with no configured repository, and a forge that cannot be read,
return `ok: false` with an explanation rather than an empty list. The
dashboard links the operator to the project overview to configure a
repository; per-file preview keeps the existing inspection-task fallback
from [goals](goals.spec.md) 3.1.

## 3.2 Preview, then confirm, then activate

Selecting a spec previews it through the existing
`POST /api/projects/{slug}/goals/preview-spec`: the excerpt pinned to a
commit, excluded sections, and criteria proposed by deterministic Markdown
extraction with no model call. The operator may preview one section heading
instead of the whole file.

**Start goal** from the preview offers the extracted criteria for editing,
a title derived from the file name, **Track only** or **Automatic** mode
with its cycle budget (1-50, default 6), the explicit Automatic confirmation
the goals spec requires before activation, and the optional admin criteria
confirmation. Confirming creates the goal and activates it in the same
step; if activation fails, the created draft stays open on its goal page
where it can be cancelled. Saving a draft without activating stays
available. Enabling Automatic never implies criteria confirmation.

**New goal** on the Goals tab opens the Specs tab. Chat **Save as goal**
still opens the text draft at `#projects/<slug>/goals?new=1`
([goals](goals.spec.md) 3.1), and the goal draft form keeps its typed-path
spec preview as a fallback for a path the browser did not list. A goal's
detail view links its pinned spec path back to this preview.

## 3.3 Orchestrators browse too

Orchestrators reach the same listing through the existing goal MCP surface:
`manage_goal` with action `list_specs` and a `project` (plus an optional
`ref` in the payload). No new MCP tool, so first-turn tool cost grows only
by the action name. The built-in orchestrator's core tool profile already
includes `manage_goal`.

# 4. Open Questions

- Should the browser also offer drafts under `docs/drafts/` or other
  non-Markdown spec formats when a forge repository uses them?
- Should listing remember the last-used ref per project, or always start
  from the default branch?

# 5. Constraints

- Single node: the listing is one bounded forge GET per load; no clone, no
  cache table, no schema change. Forge calls stay outside write
  transactions and use TLS with no redirects, through the project's
  configured [forge integration](forge-integrations.spec.md).
- Scope: workers receive `403` on the listing, the preview and goal
  creation, on REST and MCP alike. The `global` project is refused (`422`).
  A goal grants no extra repository access.
- Raw spec Markdown is untrusted DATA ([prompt-data
  isolation](prompt-data-isolation.spec.md)); extracting criteria proposes
  them for operator confirmation, it does not trust them.

# 6. Implementation Consequences

1. **Forge tree listing.** Add `PrChecker.list_markdown_files` beside
   `read_markdown_file` in `tasks/delivery.py`, a `list_project_specs`
   service function and `GET /api/projects/{slug}/specs` route in the goals
   module, and `ProjectSpecsResponse` models in `argus_core.goals`.
   `GoalSummary` gains `source_kind` and `source_path` so goal lists show
   the pinned spec without a second fetch. Add the `list_specs` action to
   `manage_goal`, regenerate the OpenAPI client with `make openapi`, and
   report the `make tool-tokens` delta.
2. **Dashboard.** Add the Specs project tab (`ProjectSpecs.tsx`, routed in
   `Projects.tsx`), point **New goal** at it, link goal rows and the goal
   detail source section to the preview, and keep the text/chat draft form
   with its typed-path fallback. Update
   [goals](goals.spec.md) 3.1 and
   [dashboard navigation](dashboard-navigation.spec.md).

## Verification boundary

- Commands:
  - `uv run pytest apps/api/tests/test_goals.py`
  - `pnpm --filter @argus/dashboard test` and `pnpm --filter @argus/dashboard typecheck`
  - `make openapi`, `make tool-tokens`, `python3 scripts/check_specs.py`, `python3 scripts/validate_docs.py`
- Verified: fake GitHub/Gitea forge trees (Markdown filtering, sorting,
  truncation, linked goals, no-repository and worker/`global` refusal) and
  dashboard tests for routing, preview and start-goal confirm-to-activate;
  browser check against a disposable data dir covered the Specs tab
  (no-repository state) and **New goal** routing to it. Chat **Save as
  goal** keeps the existing `?new=1` text-draft path, covered by the
  routing tests.
- Not verified: live production forge repositories, including a browser
  listing happy path against a real forge credential (covered by the
  fake-forge API tests).
