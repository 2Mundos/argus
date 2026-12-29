---
status: implemented
created: 2026-12-22
updated: 2026-12-29
---

# Project specs browser

# 1. Purpose and Scope

An operator looking at a project should be able to browse the Markdown specs
in its repository and turn one into an active [goal](goals.spec.md) without
typing a repository path from memory. The Specs tab lists the project's
Markdown files at a ref, shows each spec or draft file's frontmatter status,
previews a selected spec pinned to its commit, and creates a goal draft from the
deterministically extracted criteria and starts their agent review.

# 2. Non-Goals

- No local clone or checkout on the API node: listing and reading go through
  the project's forge integration, like the existing spec preview.
- No editing of repository specs, and no requirement that a project use
  Argus's spec template or `docs/specs/` layout; any Markdown file counts.
- No activation from this tab: it creates a draft with its execution mode and
  (for Automatic) a confirmed cycle budget, and starts the criteria review.
- No specs on the `global` project, matching goals.
- No live forge poll of every spec on each tab visit: status comes from the
  exact-commit index described below.

# 3. Decisions Made

## 3.1 List Markdown files through the forge

**Specs** is a tab on each non-`global` project at
`#projects/<slug>/specs`, with a selected preview at
`#projects/<slug>/specs?path=<repository-path>`. `GET
/api/projects/{slug}/specs?ref=&refresh=` (admin and orchestrator only;
workers get `403`) resolves the ref — the repository's default branch when
omitted — to an exact commit through `PrChecker`, the bounded forge client
behind the goal spec preview, outside any write transaction. Only
regular-file blobs whose paths pass the same validation as the spec preview
(`validate_spec_path`) are returned.

`*.spec.md` files sort before other Markdown, then by path. The response
carries the resolved commit, each file's path and size when the forge
reports one, optional status metadata, and the open or draft goals already
started from that path, so the list shows what is already being pursued.
Gitea serves a recursive tree in pages of at most 1,000 entries, so the
listing reads every page up to 100,000 entries; GitHub serves one response.
A page that cannot be read fails the listing, so a partial tree is never
cached. The listing is capped at 2,000 Markdown files, keeping spec and
draft files ahead of other Markdown. When GitHub truncates its response or
a cap binds, the response says `truncated: true` instead of implying
completeness.

A project with no configured repository, and a forge that cannot be read,
return `ok: false` with an explanation rather than an empty list. The
dashboard links the operator to the project overview to configure a
repository; per-file preview keeps the existing inspection-task fallback
from [goals](goals.spec.md) 3.1.

## 3.2 Cache the enriched index by exact commit

After the ref is resolved, the listing looks up a SQLite cache keyed by the
canonical repository identity and that commit SHA. A hit returns the stored
tree and status fields without reading the forge again. A branch or tag
whose head moved resolves to a new SHA and therefore misses automatically.
`refresh=true` skips the lookup, rebuilds from the forge, and replaces the
cached row. Failed forge reads are never stored.

The cache holds the bounded enriched item list (path, size, status,
frontmatter dates), tree truncation, whether status indexing finished, and
`indexed_at`. It does not store project-specific goal links: those are
queried live and merged into every response so a newly started goal appears
without waiting for a cache miss. Storage stays bounded by pruning the
oldest cache rows after an insert.

Writes go through `Database.write()` and take `indexed_at` from `tx.now`.
Forge calls stay outside the write transaction. The cache is local and
reconstructable, so instance export never includes it
([instance export](instance-export.spec.md) 3.1).

## 3.3 Read spec status from frontmatter

Only paths ending in `.spec.md` or `.draft.md` are status documents.
Ordinary Markdown has no status. After a cache miss the listing reads those
blobs with limited concurrency, the existing per-file 256 KiB cap, and an
aggregate decoded-byte budget (16 MiB). The status comes from
the frontmatter `status` field alone: `active`, `implemented`, `partial`,
`draft`, `deferred` or `superseded`. Missing frontmatter or any other value
on a status document is `unknown`. `created` / `updated` are `YYYY-MM-DD`;
a missing or invalid date is reported as absent and does not change the
status. This is more lenient than `scripts/check_specs.py`, which governs
only Argus's own specs: it requires both dates and rejects `active`. A file
skipped or unreadable under the size or aggregate budget is also `unknown`,
and the response then reports `statuses_complete: false` so the dashboard can
warn that indexing was partial.

Status meanings in the UI:

- `active`: a living spec in force; it makes no claim about how much is built.
- `implemented`: main does what the spec says.
- `partial`: some of it is not built yet.
- `draft`: proposed or agreed, not built.
- `deferred`: parked; not planned for now.
- `superseded`: replaced by another spec.
- `unknown`: the file looks like a spec or draft but its status is
  missing, unrecognized or could not be read.

Valid leading YAML frontmatter is stripped before Markdown preview and
criterion extraction so the metadata is not rendered as body text. The
preview response also carries the selected document's status and dates.

## 3.4 Preview, then confirm, then activate

Selecting a spec previews it through the existing
`POST /api/projects/{slug}/goals/preview-spec`: the excerpt pinned to a
commit, excluded sections, and the criteria and excluded items sorted by
deterministic Markdown extraction with no model call
([goals](goals.spec.md) 3.1.1). Each excluded item shows its reason and can be
restored. The operator may preview one section heading instead of the whole
file.

**Start goal** from the preview offers the extracted criteria for editing,
a title derived from the file name, **Track only** or **Automatic** mode
with its cycle budget (1-50, default 6), the explicit Automatic confirmation
the goals spec requires before activation. **Create draft & start review**
creates the draft and starts the agent review of its criteria in the same step;
if the review cannot start, the page says why and links the draft, where it can
be started again or cancelled. The goal activates from its own page once an
admin confirms the reviewed criteria ([goals](goals.spec.md) 3.1.2). Saving a
draft without a review stays available.

**New goal** on the Goals tab opens the Specs tab. Chat **Save as goal**
still opens the text draft at `#projects/<slug>/goals?new=1`
([goals](goals.spec.md) 3.1), and the goal draft form keeps its typed-path
spec preview as a fallback for a path the browser did not list. A goal's
detail view links its pinned spec path back to this preview.

## 3.5 Orchestrators browse too

Orchestrators reach the same listing through the existing goal MCP surface:
`manage_goal` with action `list_specs` and a `project` (plus optional `ref`
and `refresh` in the payload). No new MCP tool. The built-in orchestrator's
core tool profile already includes `manage_goal`.

## 3.6 Status in the Specs tab

Each status document shows an accessible badge: an icon, visible text, and
a semantic color. Color is never the only signal. Filter chips with counts
combine with the existing path search; ordinary Markdown sits under **Other
Markdown**. The tab shows `Indexed <relative time>`, whether the response
came from the cache, and a warning when status indexing was incomplete.
**Load ref** loads the entered ref from cache when possible; **Refresh**
rebuilds the index from the forge (`refresh=true`) and re-fetches the
selected preview.

# 4. Open Questions

- Should the browser also offer drafts under `docs/drafts/` or other
  non-Markdown spec formats when a forge repository uses them?
- Should listing remember the last-used ref per project, or always start
  from the default branch?

# 5. Constraints

- Single node: listing resolves the ref, then either reads the SQLite index
  for that exact commit or performs bounded forge GETs (the tree pages, plus
  status blobs for spec and draft files only). No clone. Forge calls stay
  outside write transactions and use TLS with no redirects, through the
  project's configured [forge integration](forge-integrations.spec.md).
- Status reads are bounded: concurrency, per-file size, and an aggregate
  byte budget. Partial results stay explicit (`unknown`,
  `statuses_complete: false`).
- The cache is keyed by repository and exact commit, stores no goal links,
  and is pruned to a fixed row cap. Failed reads are not cached.
- Scope: workers receive `403` on the listing, the preview and goal
  creation, on REST and MCP alike. The `global` project is refused (`422`).
  A goal grants no extra repository access.
- Raw spec Markdown is untrusted DATA ([prompt-data
  isolation](prompt-data-isolation.spec.md)); extracting criteria proposes
  them for operator confirmation, it does not trust them.
- Status badges use icon, text and color together.

# 6. Implementation Consequences

1. **Forge tree, status reads and cache.** Keep `PrChecker.list_markdown_files`
   beside `read_markdown_file` in `tasks/delivery.py`, split ref resolution
   from tree loading, keep each blob SHA, and add bounded blob reads.
   Parse canonical frontmatter in `goals/markdown.py`. Add migration
   `0111_project_spec_index_cache.sql`, `list_project_specs` cache lookup
   and store, `GET /api/projects/{slug}/specs` with `refresh`, and the
   listing/preview models in `argus_core.goals`. Pass optional `refresh`
   through `manage_goal(list_specs)`, regenerate the OpenAPI client with
   `make openapi`, and report the `make tool-tokens` delta.
2. **Dashboard.** Status badges, filter chips, cache freshness, incomplete
   warning, **Load ref** and **Refresh** on `ProjectSpecs.tsx`.

## Verification boundary

- Commands:
  - `uv run pytest apps/api/tests/test_goals.py`
  - `pnpm --filter @argus/dashboard test` and `pnpm --filter @argus/dashboard typecheck`
  - `make openapi`, `make tool-tokens`, `python3 scripts/check_specs.py`, `python3 scripts/validate_docs.py`
- Verified: fake GitHub/Gitea forge trees (Markdown filtering, sorting,
  Gitea tree pages, truncation, linked goals, no-repository and worker/`global` refusal),
  frontmatter parsing, exact-commit cache miss/hit, ref-head invalidation,
  explicit refresh, prune, incomplete status reads, live goal annotation,
  and dashboard tests for badges, filters, freshness, warning and refresh.
  A disposable-data browser check covered the Specs tab controls
  (**Load ref**, **Refresh**), the missing-credential error, and narrow
  layout. Status colors, filter chips, cache freshness and the incomplete
  warning are covered by the dashboard tests.
- Not verified: a browser listing against a live forge. This checkout had
  no local preview database or writable secret store, so the happy-path
  listing used the fake-forge API tests.
