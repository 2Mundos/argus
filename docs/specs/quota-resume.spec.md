---
status: partial
created: 2026-11-01
updated: 2026-12-29
---

# Session resume: resume the same native conversation after an interruption

# 1. Purpose and Scope

[Account selection](account-selection.spec.md) handles a provider quota notice
without spending an attempt. A `steer`-capable worker often
[pauses in place](session-continuity.spec.md) (same attempt, same session); when
the attempt *does* end (next account, non-`steer`, `session_lost`, release, …)
the next claim starts a new agent session and the
[task checkpoint](task-checkpoint.spec.md) restores files, but the model would
start over. This spec keeps the native conversation across those *ended*
attempts: the ended attempt records the Claude Code session id, and the next
claim on the same node and engine hands the agent one framed operator message
instead of a cold start. When that is not possible the claim behaves exactly as
before. Pause-in-place needs no native-session handoff because the container
stays up.

The API side is built: `task_attempts.native_session` (migration `0066`),
`argus_api/tasks/quota_resume.py`, the `native_session` field of the `/fail` and
`/exhausted` reports, `quota_resume` on the claim response and `POST
/tasks/{id}/quota-resume`. The worker side is not (Open items), so today every attempt
starts a new conversation.

# 2. Non-Goals

- No resume after a `stalled`, `timeout`, `worker_fail`, `context_overflow` or
  `env_oom` end ([session continuity](session-continuity.spec.md) 3.4), and no
  cross-node or cross-engine resume. Those stay in P4 of
  [worker efficiency](../drafts/2026-10-24.worker-efficiency.draft.md).
- No Codex, Cursor, Copilot, custom or local resume (3.6).
- No mid-attempt account switch or credential swap inside a live session
  ([session continuity](session-continuity.spec.md) 3.5); a next account ends
  the attempt instead.
- No change to the attempt counter, failure counts, the quota patterns or
  `awaiting_quota` / pause-in-place accounting beyond recording `native_session`
  when an attempt ends.
- No MCP tool: the data is channel-to-API plumbing (6).

# 3. Decisions Made

## 3.1 What is recorded

`task_attempts.native_session` is JSON `{session_id, engine, node, cause}` where
`cause` is one of `ELIGIBLE_CAUSES` (`quota`, `session_lost`, `agent_ended`,
`released`, `review_rejected`, `auth_expired`;
[session continuity](session-continuity.spec.md) 3.4); `native_session_used_by` is the attempt that
took it. Both are null for attempts that ended any other way.

## 3.2 A quota pause or a confirmed session exit records it

The worker reports `native_session` (`session_id`: 8-64 characters of
`[A-Za-z0-9_-]`, plus `engine`) on `/fail` and `/exhausted`. Argus keeps it when it
itself classifies the report as a quota pause (in `fail_task` right after
`pause_for_quota`, and in `exhausted` when no next account exists, `cause=quota`),
and on `/fail` with reason `session_lost` (a confirmed container exit, `cause=
session_lost`). The worker's heartbeat-reported session is kept for the other
eligible causes when the attempt ends that way (session continuity 3.4). A
`worker_fail`, `context_overflow`, `env_oom`, `stalled` or `timeout` end keeps
nothing, whatever the worker sent. The first write wins. The node is the caller's agent id,
never a body field.

## 3.3 The claim offer

`ClaimedTask.quota_resume` is `{session_id, engine, node, from_attempt, cause}` when
the attempt just before the claimed one has an unused session, otherwise null. An
attempt recorded before `cause` existed reads as `quota`. Only the immediately
previous attempt is offered. The attempt counter and failure count are unchanged:
`claim` bumps `attempt` and a quota pause never touches `failures`, as before.

## 3.4 Resume or fall back

The worker decides in this order, and the first match is the fallback reason:
`other_node`, `other_engine`, `engine_unsupported` (only `anthropic` can resume),
`not_available` (resume is off, 3.9), `unreadable` (the transcript is gone, empty,
over 12 MiB, or older than 14 days by its first entry). A fallback is today's fresh
session with the checkpoint restored.

To resume, the worker starts the attempt's Claude Code session from the offered id with
that session's transcript in place. `resumed` is reported only when the transcript
passes those checks and the session starts from it; any doubt is `resume_failed`. A
fresh conversation is never reported as a resume. **Not built** (Open items).

## 3.5 One message, once

On a resume the worker posts `POST /tasks/{id}/quota-resume` with the outcome
(`resumed` or `fallback` plus a reason). The call is lease-fenced, marks the
session used and records `task.quota_resume` once; it answers `{first: true}` only
the first time. The worker sends the framed message only on `first: true`. The
message uses the task-steering framing ([task steering](task-steering.spec.md)
`renderSteer`), followed by the current task text, as one inbound message. The
wording follows the offer's `cause`: "Your previous account hit a usage limit and
the account was switched." for `quota`, and "Your previous session ended
unexpectedly." for `session_lost`, and a matching sentence for each other eligible cause, each followed by "Continue from where you
stopped.". A retry, a re-claim or a second call never sends again. The accepted
cost: a crash between the take and the send loses the note, never duplicates it. A
fallback also consumes the session.

## 3.6 Engines

| Engine | Decision |
| --- | --- |
| Claude (`anthropic`) | Can record, be offered and resume, after any eligible cause (3.1), when `ARGUS_QUOTA_RESUME=1`. |
| Codex | Unsupported. Nothing shows a thread resumes under another ChatGPT account. |
| Cursor, Copilot, custom, local | Unsupported. The worker sends no session. |

## 3.7 Observing the session id

The Claude Code session id is the transcript filename `<id>.jsonl` under the Claude
home's `projects/<project>/`. The worker takes it only when exactly one non-empty
transcript was written since the claim; zero or several mean no session is recorded.

## 3.8 Way back

Not resuming is today's behaviour, so every failure mode degrades to it. There is
nothing to undo: an offered session is used once or ignored.

## 3.9 Opt-in

Resume is off unless the worker sees `ARGUS_QUOTA_RESUME=1`; any other value is off.
Off, every offer falls back with `not_available`. It stays opt-in until the operator
procedure (Verification boundary, level 3) has passed on a disposable node.

# 4. Open Questions

## Open items

- **The worker side.** Observing and sending the session id (3.2, 3.7), the resume or
  fallback decision (3.4), the one message (3.5) and the `ARGUS_QUOTA_RESUME` switch
  (3.9) existed only in the removed NanoClaw worker. `argus-worker` sends no
  `native_session` and never answers an offer.

## 4.1 Proven

With Claude Code 2.1.296 against a local fake Messages API
([spike](../research/2026-11-02.quota-resume-spike.research.md)): `claude --resume <id>`
keeps the id and resends the earlier turns, a fresh run does not, and an unknown id
fails before any request. The spike's seeding of a NanoClaw session no longer applies.

## 4.2 Not proven

- **Real accounts.** Whether Anthropic accepts a resumed conversation under a different
  account's credentials has not been run (level 3).
- **Validity cutoff.** The provider's retention of a conversation is unknown.
- **Resume after `session_lost`.** Resuming a conversation whose session died (OOM,
  crash, host restart) has not been run against a real provider.
- **Across nodes** a resume is unsupported (see [task checkpoint](task-checkpoint.spec.md)).
- **Codex with another account.** Unverified, so unsupported (3.6).

# 5. Constraints

- The offer comes from the previous attempt of the same task only; nothing crosses
  tasks.
- Writes use `Database.write()` and `tx.now`; no network call in a transaction.
- The session id is not a secret, but it is recorded only with a node and engine,
  and the report validates its shape.
- The worker adds no new required service.

# 6. Implementation Consequences

- Migration `0066_quota_resume.sql`; API models in `argus_core.accounts` and
  `argus_core.tasks`; `make openapi` regenerates the contract.
- Entry points: REST only. Routines and the orchestrator do not need it; an MCP
  tool would add nothing, because the claim is the only reader.
- The worker side is not built (Open items).

## Verification boundary

1. **Fake and unit (done).** `uv run pytest apps/api/tests/test_account_failover.py`
   (record on a quota pause and on a confirmed session exit, counters, offer,
   take-once, lease fence, fallback consumes).
2. **Disposable runtime (done, 2026-11-02).** The [spike](../research/2026-11-02.quota-resume-spike.research.md)
   ran the real `claude` CLI against a fake Messages API, with no credentials (4.1).
3. **Real two accounts (not done; needs the worker side first).** The operator runs it, on a disposable node:
   1. Use a disposable node and a test repository, with two disposable Claude
      accounts A and B in the pool, A preferred, and `ARGUS_QUOTA_RESUME=1` in the
      pool's `env`. Credentials stay in Argus; nothing is pasted into chat or
      logs.
   2. Create a task that asks the agent to remember a random marker and reply,
      then wait for a second message.
   3. Run it while A is at a usage limit it reached in normal use. Do not generate
      traffic to exhaust it. Marking A exhausted through the API does not count:
      only a quota notice from the session itself records the session (3.2).
   4. Expected: attempt 1 ends as a quota pause with `native_session` set; attempt 2
      is claimed on the same node with B; `task.quota_resume` shows `resumed`; the
      host log shows `Resuming agent session <id>` with the attempt-1 id; the agent
      states the marker without being told it again.
   5. Abort and unset the flag if any of these happen: the claim lands on another
      node or engine, an authentication error follows the resume, a transcript or
      credential appears in any log or event, the attempt hangs after the resume, or
      the marker is missing while `resumed` was reported. Then file what was seen.
