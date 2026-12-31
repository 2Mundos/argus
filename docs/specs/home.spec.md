---
status: implemented
created: 2026-10-16
updated: 2026-12-31
---

# Home

# 1. Purpose and Scope

[Today](dashboard-navigation.spec.md) opens at `#dashboard` and keeps the
`#home` redirect. The signed-in shell has navigation with expandable server
readiness checks, a workspace, the compact [workers and goals](live-work.spec.md)
rail and the live status bar. Today has three panels.

1. **Work** opens first. Show up to five rows per section across all projects.
   Start with Inbox items ordered by impact, then work in progress (claimed
   or in review), then completed tasks. Skip active rows already in the
   visible Inbox list. Surface critical alerts above the work list.
   Task lists use newest creation first, excluding archived tasks and review children.
   Success alone makes no claim about a merge or a completion time. Link to the
   complete Inbox and filtered boards. Keep errors distinct from empty lists.
   Selecting a row shows its details alongside the list, or in place of it on
   phones with a way back. Use the Inbox answer flow and its reported blocked
   tasks. Preserve the selected decision and its draft across live reordering.
   Batches remain in Inbox. Task previews link to full details.
2. **Overview** — five summary cards (Tasks across the full width, then Agents,
   Pools, Inbox and Accounts), each listing every state in that group (zeros
   included) plus the total and linking to its existing tab (no chart). The card
   header is an icon, the label, and the total at the end of that row. The Accounts
   card says quota is not measured by Argus. A **Needs attention** card appears
   above them, outlined by its most severe item
   ([visual design](dashboard-visual.spec.md)), only when an item exists or a source could not be read (a fully loaded empty
   fleet does not claim an all-clear sentence). The card starts collapsed and
   shows a count per severity (critical, attention, info). A button expands the
   item list. **Recent activity** is a table of
   the latest events (time, type, detail, status, actor) with a link to Events;
   and navigation-only shortcuts to create a task, open Agents, open Pools,
   open Inbox and open Events.
3. **System** — cards from `GET /api/system`, not another copy of the Overview
   counts. Background loops sit in one card, with the sentence that heartbeats
   prove a process is alive. Beside it, a card lists the oldest ready task, open
   decisions and events written, and a storage card lists database size, WAL size
   and disk free bytes (not a percentage). A pools card lists each pool's live,
   desired and cap. Task and agent state counts stay on Overview and inside **All
   states**. Version and uptime stay in the navigation box. **All states** starts
   open: every state of every core enum, zeros included, and it can still be
   collapsed. The readiness checks themselves live in the collapsed navigation box.

Heartbeats and `running` still prove only that a process is alive. Home says so.

Totals come from one read-only endpoint, `GET /api/overview`, readable by the
manager, orchestrator and admin scopes (never workers). The dashboard uses the API
only and the existing live stream: it refetches when events arrive and after every
reconnect. Becoming live the first time is not a reconnect, so it does not start
another fetch or discard the one already in flight. A refetch leaves data on screen
until the new response arrives; a view that is still empty shows the first response
that returns.

# 2. Non-Goals

- Not a metrics or time-series system; no history charts.
- No quota, token or spend figures on Home: they live on the Accounts tab
  ([account usage](account-usage.spec.md)). Home adds no near-limit alert.
- No model/LLM availability verdict. Heartbeats and `running` prove a process is
  alive, not that a model answers; Home says so and does not infer more.
- No new tables, migrations, services, dependencies or write endpoints.
- No invented time windows or thresholds.

# 3. Decisions Made

- **One snapshot.** The endpoint runs every `GROUP BY` in one read transaction, so
  the numbers agree with each other. Totals are whole-table counts, independent of
  list page sizes (`/api/tasks` caps at 500; Home does not).
- **All states, always.** Every member of `TaskState`, `AgentState`, `Role`,
  `PoolStatus`, `InstanceState`, `AccountState`, `DecisionState`, `DecisionKind`,
  `Audience`, `PageState`, `ProposalState` appears with an explicit `0` when empty.
- **0, unknown and error are different.** `0` is a measured zero. A source that is
  loading shows a loading note, a failed one shows its error with Retry, and a
  source that has data but whose refresh failed (or the stream is down) is marked
  stale. Attention never reads "Nothing needs attention" while a source is missing.
- **Current versus history.** `agents.by_state.lost` and `instances.by_state.terminated`
  are history and live only in All states. The attention signal is
  `agents.lost_on_unfinished_instance`: lost agents whose instance is not yet
  terminated, i.e. a rollout still in progress. A replaced, healthy rollout therefore
  raises no standing alert.
- **Failed tasks are info.** Nothing records whether a failure was handled and no
  window is defined, so `failed` is informational and never critical.
- **Attention rules** (severity, then items needing a person first, then count):
  - critical: a failing readiness check; a pool whose status is not `ok`; a provider
    with accounts but none `available`.
  - attention: degraded check; pool with `running < desired`; exhausted accounts; an account whose last rejection is newer than its last
    acceptance (or rejected, never accepted; from `GET /api/accounts`, skipped when
    the caller cannot read it, [account usage](account-usage.spec.md) 3.5);
    lost agents on unfinished instances; blocked tasks; tasks awaiting approval;
    open decisions; stream offline; a source that could not be loaded.
  - info: tasks in review; failed tasks; terminating instances; open knowledge proposals.
- **`holding_claims`** counts distinct live agents with a claimed task. It is not a
  health statement.
- **No secrets.** The payload holds counts, enum values, provider and pool names and
  one timestamp; no credentials, secret references or free text.
- Home keeps every other tab, `#tasks` included. The blocked, awaiting-approval,
  in-review and failed links open the Tasks board filtered to that state
  (`#tasks?state=blocked`, `awaiting_approval`, `in_review`, `failed`). The filter
  lives in the hash, so reload, back and forward keep it. The board shows the active
  filter with a Clear control back to bare `#tasks`, requests only those states, and
  reports the filtered total from the API. A repeatable `state` is the only filter;
  unknown values, more than nine states or a query over 256 characters fall back to
  the unfiltered board (`taskRoute.ts` is the one parser). Counts, thresholds and
  acknowledgement rules are unchanged.

## Endpoint contract

`GET /api/overview` → `Overview` (401 without a valid token, 403 for workers).
Authoritative models: `apps/api/src/argus_api/overview.py`.

```
as_of: datetime
tasks: {state: int}                       # all TaskState members
agents: {by_state, by_role: {role: {state: int}}, holding_claims, lost_on_unfinished_instance}
pools: {by_status, total, desired, max, live, running,
        items: [{name, status, desired, max, live, running}]}
instances: {by_state, draining}
accounts: {by_state, total, by_provider: {provider: {state: int}}, next_reset_at, quota_measured}
decisions: {by_state, open_by_kind, open_by_audience}
knowledge: {pages_by_state, proposals_by_state}
```

# 4. Open Questions

- Should failed tasks page after a defined window or once acknowledged? Needs an
  owner's decision and probably a field recording acknowledgement.

# 5. Constraints

- Single node, SQLite only: no new service, table, migration or dependency.
- The overview endpoint stays read-only. Work uses the existing task, inbox
  and decision APIs.
- UI text is English. Layout works from 390 px to 1440 px, tables scroll inside
  their container, severity is conveyed by icon and word as well as colour, and the
  attention region is `aria-live="polite"`.

# 6. Implementation Consequences

- Backend: `apps/api/src/argus_api/overview.py`, route in `ops_routes.py`, tests in
  `apps/api/tests/test_overview.py`.
- Frontend: `views/Home.tsx`, `overview.ts` (types and attention rules), the
  work list in `views/Today.tsx`, shared answers in `views/DecisionCard.tsx`
  and the shell in `App.tsx`.
- After `make openapi` and regenerating `packages/api-client/src/schema.d.ts`,
  replace the local `Overview` types with `components["schemas"]["Overview"]` and
  drop `getJson`.

## Verification boundary

- Commands:
  - `uv run pytest -q -p no:cacheprovider apps/api/tests/test_overview.py`
  - `pnpm --dir apps/dashboard test` (includes `overview.test.ts` and `views/Home.test.tsx`)
  - `make test` runs the whole Python and Node suite.
- Verified with unit tests and a simulated API in Chromium at phone and desktop widths.
- Not verified with a screen reader or on a deployed node.
