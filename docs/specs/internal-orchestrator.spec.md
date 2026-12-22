---
status: implemented
created: 2026-10-30
updated: 2026-12-22
---

# Internal Orchestrator

# 1. Purpose and Scope

Today an orchestrator always starts outside Argus: an admin mints a bootstrap
token with `role: orchestrator` and wires an agent to the MCP server
([worker lifecycle](worker-lifecycle.spec.md) 3.6). A fresh install therefore
does nothing with a goal until someone builds that setup. This spec lets Argus
**host its own orchestrator**, and makes a **chat** with it the main page of the
dashboard.

The internal orchestrator is an LLM agent with the **same contract** as an
external one: the `orchestrator` scope, the Argus MCP tools and the
`argus-orchestrator` skill ([MCP operations](mcp-operations.spec.md) 3.4). It is
not a new rule engine; deterministic recovery stays in
[failure classes](failure-classes.spec.md), the reaper and the reconciler.

It runs on the **`builtin`** runtime — an agent loop inside the Argus process
that calls a model API with an API-key, `custom`, or `local` account
([built-in orchestrator](builtin-orchestrator.spec.md)). The retired
`nanoclaw-orchestrator` Docker runtime has been removed.

In scope:

- A system-owned orchestrator pool (`runtime: builtin`, `target: inprocess`)
  and its enable switch.
- Conversations and messages: storage, the agent chat transport, the
  dashboard chat page and the **Updates** thread.
- Its authority (the orchestrator scope, minus fleet scaling) and attribution.
- Spend: usage per turn, a daily cap, cost per conversation.
- Improvements to the shared `argus-orchestrator` skill, and how they are measured.

Getting a first account, worker and orchestrator is the
[onboarding](onboarding.spec.md) spec. Related: [task steering](task-steering.spec.md)
(the closest existing message path), [task cost](task-cost.spec.md),
[settings](settings.spec.md), [home](home.spec.md).

# 2. Non-Goals

- **Not a replacement for external orchestrators.** They keep working, and may run
  next to the internal one. Concurrent managers are already safe
  (`expected_version`, `request_id` replay, `decision_not_open`).
- **No in-process workers.** Only the orchestrator may run inside the Argus
  process (the `builtin` runtime), and only through the same REST and MCP
  contract as a remote agent. Task work always runs in a worker pool.
- **No fleet scaling by the internal orchestrator** in this version: no launch,
  scale, pool create or requeue-recycle (3.4).
- **No chat for external orchestrators or workers.** Chat is between admins and
  the internal orchestrator only.
- **No decision actions from the chat UI.** No accept, approve or answer buttons
  in a chat thread; those remain in Inbox and Tasks, where versions and evidence
  are checked. Human messages offer a **Save as goal** shortcut that opens a
  project goal draft pre-filled from that message ([goals](goals.spec.md) §4.5).
- **No token streaming** of replies.
- **No `goal` task kind.** Persistent objectives live as first-class
  [goals](goals.spec.md), not a task kind (3.6).
- **No deletion** of conversations or messages; archive only.
- **Off by default.** Nothing runs or spends until an admin enables it
  ([single node](single-node.spec.md) 3.5, in spirit: it spends quota unasked).

# 3. Decisions Made

## 3.1 Hosting: a system pool

- The system pool runs solely on the **`builtin`** in-process runtime
  (`runtime: builtin`, `target: inprocess`;
  [built-in orchestrator](builtin-orchestrator.spec.md) 3.1–3.2). The retired
  `nanoclaw-orchestrator` template and Docker container orchestrator have been
  removed; `orchestrator.runtime` accepts `auto` or `builtin` (both resolve to
  `builtin`).
- The pool is **system-owned** (`pools.system = 'orchestrator'`): `max_replicas: 1`,
  it cannot be deleted, and `scale_pool`, `launch_worker`, pool updates, and
  pool deletion answer `409 system_pool`, naming `orchestrator.enabled` as the
  way to stop it. The Pools tab shows no scale or edit controls for it, only a
  link to that switch in Settings. It is excluded from the "first worker" fact
  in onboarding and from worker-pool totals, and listed apart on the Pools tab.
- **Enable switch:** the global setting `orchestrator.enabled` (bool, default
  `false`) is the only source of truth. Writing `true` checks for a
  built-in-capable account, creates or converges the built-in system pool, and
  sets `desired_replicas` to 1; writing `false` sets it to 0, which drains: the
  turn in flight finishes, new messages queue (3.3).
- The orchestrator **leases accounts like any agent**
  ([account selection](account-selection.spec.md)), preferring the setting
  `orchestrator.model` (a harness engine/model; default: the best-priority
  built-in-capable account's default model). If it cannot be served, ordinary
  fallback applies. Having no task, it leases its engine with no `task_id`
  ([account selection](account-selection.spec.md),
  [built-in orchestrator](builtin-orchestrator.spec.md) 3.4).
- **Model preference.** `orchestrator.model` is one of:
  - `<engine>/<model>` with a harness engine (`claude`, `codex`): the lease on
    that engine's provider carries `model`;
  - `local` or `custom`, optionally `/<model>`: the lease on that provider has
    the model in `settings.model` (and, for `local`, in the returned
    credential's `model`; nothing stored changes), replacing the account's own.
    Without a model the account's own applies.

  The task-less lease first tries the preferred provider; when none of its
  accounts can serve, the ordinary ranking applies, with no preferred model.
  Without a preferred model on the leased harness provider, the built-in loop
  uses the host model policy's default harness model for that engine. Any other
  value is no preference.
- **Failover.** On a provider limit (402/429), the built-in loop reports the
  account exhausted with no `task_id`, leases the next built-in-capable
  account, and continues the same step on it with a switch notice prefixed to
  the reply ([built-in orchestrator](builtin-orchestrator.spec.md) 3.4). With
  no account left, the reply names the earliest reset and chat waits until a
  lease succeeds (3.3, offline). The failover event is on the agent, not a
  task. A rejected credential (401/403) records `account.auth_rejected` (no
  task), does not exhaust the account, and the reply names the account so an
  admin can sign it in again.
- The skill is loaded at startup from the server's
  `skill://argus-orchestrator/SKILL.md` resource via MCP `resources/read`, so
  it always matches the running server.

## 3.2 Conversations and messages

- Table **`conversations`**: `id`, `kind` (`chat` | `updates`), `title`,
  `title_source` (`orchestrator` | `admin`), `created_by`, `archived_at`,
  `session_ref` (kept nullable for historical compatibility; stays null on
  `builtin`), `created_at`, `updated_at`. Exactly one
  `updates` conversation exists; it is created with the system pool and is never
  archived.
- Table **`messages`**: `id`, `conversation_id`, `author` (`admin:<label>` |
  `orchestrator:<agent id>` | `system`), `body` (Markdown), `state` (`queued` |
  `delivered` | `answered` for human messages; `posted` for others), `truncated`,
  `turn_id`, `created_at`, `delivered_at`.
- **Who may write:** admin tokens only (`POST /api/conversations`,
  `POST /api/conversations/{id}/messages`). Orchestrator and worker tokens get
  `403`. Any admin may read every conversation.
- **Limits:** human messages 1 to 8000 characters after trimming, or empty when
  the message has attachments; at most 20 `queued` per conversation
  (`409 too_many_queued`); one message per second per conversation
  (`429 rate_limited`, with the wait). Orchestrator replies are capped
  at 32 KB; a longer reply is cut and stored with `truncated: true`.
- Bodies pass through the same redaction as the [task live log](task-live-log.spec.md)
  before storage.
- **Titles:** a chat never shows a placeholder. The moment its first human message
  is stored, the title becomes that message's first line (whitespace collapsed, at
  most 60 characters). The orchestrator replaces it with a better one by starting a
  reply with a `TITLE:` line ([3.3](#33-transport-agent-chat-routes)); the reply's
  `title` field carries it. An admin may rename (`PATCH /api/conversations/{id}`
  `{title}`), after which neither of the above changes it. `New chat` is only the
  name of the button that starts a conversation, never a conversation's title. A
  chat with that placeholder and no message is not listed: it exists only once
  someone has spoken in it.
- **Archive:** `POST /api/conversations/{id}/archive` and `.../unarchive`. Archived
  conversations leave the default list (`GET /api/conversations?archived=true` also
  returns them); their messages stay, and a message posted to one is `409 archived`.
  The dashboard calls this **Delete** and **Restore** (3.8); nothing is erased, and
  Updates cannot be archived.
- **Attachments.** An admin may attach any file to a chat. Bytes live in the
  local artifact store under `conversations/{conversation_id}/{attachment_id}`
  (same size cap as a task artifact, default 100 MiB). Metadata is table
  **`message_attachments`**: `id`, `conversation_id`, `message_id` (null until
  the file is sent), `filename` (the original name, 1–200 characters, no path),
  `media_type`, `size`, `sha256`, `created_by`, `created_at`. A file is uploaded
  first (`POST /api/conversations/{id}/attachments?filename=` with the raw body)
  and then linked by `attachment_ids` on `POST .../messages`. A message needs
  text or at least one attachment. At most 10 files per message and 50 per
  conversation (`413 too_large`, `409 attachment_limit`). An already-linked id
  is `409 attachment_linked`. Archived chats refuse uploads and posts. Files
  stay when a chat is archived. Workers never see them. The internal
  orchestrator reads them on a claimed message and through
  `GET .../attachments/{id}/content` (bytes) and `.../text` (UTF-8 slices, or
  `binary` plus `content_base64` for other types) and the MCP tool
  `read_chat_attachment`. That tool is not a chat transport: there are still no
  MCP tools to list or post conversations.
- Events: `conversation.created`, `conversation.updated`, `chat.message`,
  `chat.turn` (`started` | `finished`). The dashboard reads them over the existing
  SSE stream and resumes from `Last-Event-ID`.

## 3.3 Transport: agent chat routes

- Chat travels only through the agent chat routes below, consumed by the
  built-in orchestrator loop ([built-in orchestrator](builtin-orchestrator.spec.md)
  3.7). **No MCP tools list or post conversations**; the orchestrator
  never calls a tool to send chat. A claimed human message carries its
  `attachments`; the inbound prompt names each file (id, filename, type, size)
  and tells the orchestrator to read it with `read_chat_attachment` (text as
  UTF-8, other types as base64 slices).
- **Inbound:** the loop long-polls `GET /api/agents/me/chat?wait_s≤30` (the
  `claim_task` pattern) for messages of its conversations. Each claimed message
  is acknowledged (`state: delivered`) idempotently by message id.
- **Outbound:** replies post to `POST /api/agents/me/chat/{conversation_id}`,
  which stores the reply and marks the human messages of that turn `answered`.
  A reply may begin with one line `TITLE: <2 to 6 words>`: the loop removes it
  from the text and sends it as `title`. A line elsewhere, a title with nothing
  after it, or an empty one is ordinary text. Inbound prompts of a conversation
  whose title is still the orchestrator's to set (`title_source: orchestrator`) ask
  for the line once, on the reply that first settles what the chat is about.
- **Trust:** a human chat message is a **trusted operator instruction** from an
  admin, framed as such. A `system` message is a server notice, not an admin
  instruction. Everything the orchestrator reads through tools (task
  specs, results, artifacts, knowledge) stays untrusted DATA
  ([prompt-data isolation](prompt-data-isolation.spec.md)).
- **Offline:** while the orchestrator is not live (disabled, starting, lost, every
  account in quota, daily cap reached), messages stay `queued` and are delivered
  in order when it returns. The chat header shows its liveness and the reason
  from the existing agent, instance and account state.
- **Progress:** while a turn runs, the thread shows one "working…" line with the
  orchestrator's latest live-log activity ([live work](live-work.spec.md)).

## 3.4 Sessions and concurrency

- Each turn is built from the thread's messages and its originated tasks
  ([built-in orchestrator](builtin-orchestrator.spec.md) 3.5), with no
  persistent container session (`session_ref` stays null), so restarts need no
  session recovery.
- Updates turns start from queued notices (inbox wake, inbox sweep, task
  updates) or admin messages. Proactive posts ("3 reviews wait on a human",
  "the tasks from *Fix login* are done") are a reply to Updates.
- **Task update notices.** When a task with an `origin_conversation_id` ends,
  Argus queues one `Task update.` notice on that conversation
  ([built-in orchestrator](builtin-orchestrator.spec.md) 3.10). Updates also
  accepts admin messages. A reply posted outside any active turn is stored with
  no `turn_id`, never dropped.
- **Inbox wake.** When a decision opens with audience `any` or `orchestrator` and
  `orchestrator.enabled` is true, Argus queues one message on Updates (`author:
  system`, `state: queued`) so the chat long-poll delivers it at once. The message
  names the decision id, kind and audience, and does not copy the question text.
  A notice already queued is not duplicated; once that notice is claimed, the next
  such decision queues another. Audience `human` does not wake it. If Updates
  already holds 20 queued messages, the decision still opens and the notice is
  skipped. The channel frames that `system` message as a server notice.
- **Inbox sweep.** Not everything the inbox shows is a decision, and a decision can
  open while the orchestrator is off or Updates is full. Each time the orchestrator
  starts a chat long-poll, Argus queues one notice (`source: sweep`, a row count,
  no ids or text) when the inbox holds rows newer than the latest notice's delivery
  that the orchestrator may act on: open decisions of audience `any` or
  `orchestrator`, and `blocked`, `pending` (failed dependency) or quiet `claimed`
  tasks with no open decision. Human decisions and tasks in review or approval
  waiting on something else do not count. A notice covers every row that existed
  when it was delivered, so an item the orchestrator cannot settle does not wake it
  again; only newer rows do. With the orchestrator off or not polling, nothing is
  queued; the backlog is announced once when it polls.
  A wake turn that is never answered expires like any stale turn; that does not
  confirm anything was answered. The inbox wait of the skill stays the fallback.
- At most **one turn in flight per conversation**; later messages queue behind it.
  At most `orchestrator.max_concurrent_turns` (default 2) conversation turns run at
  once, plus the Updates loop.

## 3.5 Authority and attribution

- The internal orchestrator holds exactly the `orchestrator` scope
  ([worker lifecycle](worker-lifecycle.spec.md) 3.6), with one REST-enforced
  restriction: an agent of the system pool gets **`403 internal_orchestrator`** on
  `launch_worker`, `scale_pool`, `create_worker`, setting `desired_replicas`,
  `recycle_instance` with `requeue=true`, and `drain_agent`. It keeps read-only
  fleet diagnosis and `recycle_instance` without requeue. Hiding a tool is not
  access control; the check is in the route.
- It answers `orchestrator` and `any` audience decisions. `human` ones stay for
  admins. An `any` decision it cannot settle stays open for an admin.
- Its actions are attributed `orchestrator:<agent id>` as today, and events carry
  `actor_internal: true` when the agent belongs to the system pool, so the Events
  view can filter "what the internal orchestrator did".

## 3.6 Goals and conversation task origins

- Persistent, multi-task objectives live as first-class [goals](goals.spec.md)
  attached to a project, while ad-hoc requests in chat still originate tasks
  directly. Tasks the orchestrator creates while working a conversation turn
  carry **`origin_conversation_id`** (nullable column on `tasks`, set by the
  server from the turn the agent is in, not from a tool argument). The turn is
  the one named by the `X-Argus-Chat-Turn` header when the runtime sends it and
  it is live; otherwise the agent's single turn in flight, else Updates; with
  several turns in flight and no header, none
  ([built-in orchestrator](builtin-orchestrator.spec.md) 3.6). Tasks created in
  the Updates loop carry the Updates id. A human message in chat can be promoted
  to a goal draft via **Save as goal**, recording `origin_conversation_id` and
  `origin_message_id` on the goal.
- A thread lists the tasks it originated (chips with state). Task detail links back
  to its conversation.
- External orchestrators and humans create tasks as today, with
  `origin_conversation_id` null.

## 3.7 Spend

- The channel reports token usage per turn, as attempts do
  ([task cost](task-cost.spec.md)); Argus prices it with the same price table and
  unpriced-model handling, attributed to the conversation (or Updates), never to a
  project's task costs.
- **Daily cap:** `orchestrator.daily_budget_usd` (number, default `5`). When the
  estimated spend since 00:00 UTC reaches it, Argus stops delivering messages
  (they queue), the Updates loop pauses, and a `system` message is posted to
  Updates. It resumes at the next UTC day or when an admin raises the cap. An
  unpriced model counts as unknown, and the cap then says so instead of treating
  the spend as zero.
- Each thread header shows its estimated cost; the Cost tab gets an
  **Orchestrator** row next to the projects ([cost view](cost-view.spec.md)).

## 3.8 Dashboard

- With `orchestrator.enabled`, the default route is **`#chat`**; otherwise
  `#dashboard` (the renamed Home, [onboarding](onboarding.spec.md) 3.4). With the
  orchestrator off, `#chat` shows an empty state that opens onboarding step 3.
- Layout inside the existing three-column shell: the left nav stays; a
  conversation list (Updates pinned first, then by recency, with **New chat**)
  sits beside the thread; messages show only their text, as in any agent chat:
  the admin's right-aligned, the orchestrator's plain, system notices muted, with
  no author or time, and any files as name chips that download; the thread and
  composer are centred with the orchestrator status and conversation cost in the
  header; the right worker rail stays. At 390 px the conversation list becomes a
  drawer. The composer has a paperclip: picked files sit as chips until send, a
  message may be files alone, and send uploads then posts.
- **Delete and restore.** Delete archives the chat (3.2) at once, with no
  confirmation, because nothing is lost. Each chat row has a small **×** that shows
  on hover or keyboard focus (always, where there is no hover), and the open chat has
  a trash button in the corner of the thread; neither takes any layout space, and
  Updates has neither. Deleted chats are listed in a collapsed **Deleted** group at
  the end of the list, each with a restore button on hover; opening one shows its
  messages read-only with **Restore** in place of the composer, and a restored chat
  returns to its place by recency. Deleting the chat that is open returns to the
  empty home.
- **Verification limit.** The header status is registration and heartbeat
  evidence from the system pool, its instances and the orchestrator agent
  (`Registered`, `Starting`, `Draining`, `Stale`, `Lost`, `Ended`
  for a gone agent, `Offline`, `Unreachable`, and `Status unknown` while a read
  loads or after one fails, even when an older result is still held). It never says
  "Live" or "ready": no API exposes the daily budget spend against its cap, so the
  header says the budget is unknown, and it shows harness account capacity only
  from the engine catalog (`leasable`; `busy` means at `max_leases`; executor-only
  and moved forge accounts do not count; missing data is unknown, not free).
  Showing a verified ready/capped state needs a readiness signal from the API and
  is separate work.
- Replies render as Markdown; task, decision and agent ids render as the existing
  chips (links). No action buttons.

## 3.9 The `argus-orchestrator` skill

One skill for every orchestrator, still one file, still served unchanged
([MCP operations](mcp-operations.spec.md) 3.4), still checked by the test that
fails on a tool name that does not exist. It gains:

- **Planning playbook** (core): size a task for one worker and one reviewer; a
  spec and acceptance template; `depends_on` vs `parent_id`; how to pick a
  difficulty.
- **Reporting back** (core): in a thread, say what was created (as ids), what
  waits on a human and why; close the loop when the `Task update.` notice for that
  conversation arrives, not by waiting inside a turn.
- **Confirm before acting:** post the plan and wait for an explicit go before
  creating tasks when the plan has more than `orchestrator.confirm_above_tasks`
  (default 3) tasks, any `hard` task, or a `budget_usd` above
  `orchestrator.confirm_above_usd` (default 10). Read the thresholds with
  `get_settings`. This is guidance, not a REST rule.
- **Cost awareness:** set `budget_usd` on large tasks; read the task's cost before
  retrying an expensive one.
- **Coverage** of steering, routines, independent review and attachments.
- **An internal section** that applies only to the internal orchestrator: chat
  etiquette, the Updates thread, `origin_conversation_id`, and the 3.5 limits.
- **A tighter structure:** short rules first, tables kept, a smaller prompt.

## 3.10 Settings

| Key | Type | Default |
| --- | --- | --- |
| `orchestrator.enabled` | bool | `false` |
| `orchestrator.runtime` | `auto` \| `builtin` | `auto` ([built-in orchestrator](builtin-orchestrator.spec.md) 3.1; stored `"nanoclaw"` loads as `"builtin"`) |
| `orchestrator.model` | `<engine>/<model>`, `local[/<model>]`, `custom[/<model>]` or null | `null` (best-priority account) |
| `orchestrator.daily_budget_usd` | number ≥ 0 | `5` |
| `orchestrator.max_concurrent_turns` | int 1–4 | `2` |
| `orchestrator.confirm_above_tasks` | int ≥ 0 | `3` |
| `orchestrator.confirm_above_usd` | number ≥ 0 | `10` |

All are global only, admin-written, and follow the [settings](settings.spec.md) registry rules.

# 4. Open Questions

- **Fleet scaling.** When the internal orchestrator has a track record, lift the
  3.5 restriction (perhaps up to `max_replicas` only, as for external ones).
- **Mid-turn messages.** Whether a message sent during a turn should be injected
  into it (like a steer) instead of queuing behind it.
- **Token streaming.** Would need a streaming path through replies.
- **More than one internal orchestrator** (per project) is not considered.

# 5. Constraints

- Single node: two new tables, one column, the existing heartbeat, event
  bus and SSE paths. No broker, no new service. The only model client in the API
  process is the built-in runtime's, which reaches Argus through REST and MCP like
  any agent ([built-in orchestrator](builtin-orchestrator.spec.md) 5).
- All writes go through `Database.write()` with `tx.now`; the daily cap uses
  `tx.now` for the UTC day.
- Additive migrations only: `conversations`, `messages`, `message_attachments`,
  `tasks.origin_conversation_id`, `pools.system`, and orchestrator usage rows.
- Prompt-data isolation holds: only admin chat messages are trusted instructions.
- Off by default; an install that never enables it sees no behaviour change except
  the `#home` → `#dashboard` rename.

# 6. Implementation Consequences

**API and dashboard:** migration for the tables and columns above; the built-in
system pool (`orchestrator.py` and `orchestrator_builtin/`);
`system_pool` and `internal_orchestrator` refusals in the fleet routes; the
settings; conversation routes, agent chat routes, limits and redaction;
chat attachments (`message_attachments`, upload/link/download/text, MCP
`read_chat_attachment`);
`origin_conversation_id` set from the active turn; usage per turn and the daily
cap; events; the `#chat` route, conversation list, thread, composer, status
header and cost; the Cost tab row; regenerated `openapi.json` and `schema.d.ts`.
Tests: role minting, every refusal, enable/disable converging the pool, queueing
while offline, per-conversation ordering and the concurrency cap, limits,
truncation, redaction, the cap pausing and resuming, `origin_conversation_id`
on created tasks, an inbox decision of audience `any` or `orchestrator`
waking Updates once while the orchestrator is enabled, and the inbox sweep
(backlog, tasks blocked without a decision, each row announced once).

**Skill:** 3.9 rewritten in `apps/api/src/argus_api/skills/argus-orchestrator/SKILL.md`;
`apps/api/bench/mcp_inbox.py` gains a chat journey and a planning journey with
deterministic checks on the tool trace: every accept follows an evidence read,
no bulk answers, a plan is posted before more than the threshold of creates, and
created tasks carry `origin_conversation_id`.

## Verification boundary

- Commands: `make check`; `apps/api/tests/test_builtin_orchestrator.py`,
  `apps/api/tests/test_conversations.py`, and
  `uv run python apps/api/bench/mcp_inbox.py`.
- Verified: storage, routes, refusals, routing and built-in orchestrator
  behaviour at the unit and fake-API level; skill behaviour only at the fixture
  level (scripted tool traces against seeded data).
- Not verified: orchestrator behaviour with real inference. A manual procedure
  (a runbook: enable on a disposable node, run the bench scenarios through a real
  session, record the traces) is required before the planning and confirmation
  behaviour can be called shipped.
