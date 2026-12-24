---
status: draft
created: 2026-12-24
updated: 2026-12-24
---

# Questions from a native worker

# 1. Purpose and Scope

A native worker cannot ask. The path exists end to end: `POST /api/tasks/{id}/ask` opens a
decision and pauses the claim in place ([session continuity](session-continuity.spec.md)
3.2), the worker loop delivers an `ask` directive and waits, and the answer returns as a
steer. But no native engine ever emits that directive, and no prompt says that a question
is possible. NanoClaw had `ASK:` and `ASSIST:` lines, which went away with it.

So an agent that needs a decision guesses, or ends its turn with the question in prose. That
prose is taken as the final reply, and the task completes with the question unread.

This spec gives every native harness one way to ask, the rules for when to use it, and what
the worker does with a question that Argus refuses.

# 2. Non-Goals

- No new endpoint, decision kind, table or migration, and no change to who may answer
  ([worker lifecycle](worker-lifecycle.spec.md) 3.10).
- No reading of prose. Neither a question mark nor a leading `ASK:` is a question, just as
  prose is never a checklist ([native worker](native-worker.spec.md) 3.10).
- No question from a delegated executor. It returns its report to the harness, which may ask.
- No way for a reply to declare failure. A worker that is stuck asks for assistance.
- No chat notification of an open question; that integration is separate.

# 3. Decisions Made

## 3.1 A question is a final reply

The agent ends its turn with one JSON object:

```json
{"question": {"text": "Keep the old endpoint for one release?",
              "options": ["keep it", "remove it now"]}}
```

| Field | Meaning |
| --- | --- |
| `text` | Required, non-empty. It must stand on its own: the reader sees the question, not the session. |
| `options` | Optional, two or more choices. |
| `category` | `decision` (default), or `assistance` for a missing tool, credential or service. |
| `resource` | With `assistance`: what is missing, for example `postgres`. |

It is the same envelope as a completion (native worker 3.10), so one rule covers every
engine, and it works where a command would not: Codex runs commands without network, and
Muse cannot run any. A command that waited for the answer would also hit the engines' own
tool time limits.

- The last envelope in the reply decides. An object with a `question` is a question even
  when it also has a `checklist` or `data`; both are ignored, because a task that waits for an
  answer is not complete.
- An object whose `question` has no usable `text` gets one guidance turn with the exact form.
  A second one is handled as the reply it would be without `question`.
- If a steer is waiting when the turn ends, the agent gets the steer first and the question is
  not sent: the steer may already answer it. The agent asks again if it does not.

## 3.2 What the agent is told

Every task prompt gets the form above and these rules, in a few lines:

- First settle what the task, its clarifications, the repository and its tools can settle.
- Ask for a decision only when the choice changes scope, cost or permission, and a wrong guess
  would be expensive to undo. Otherwise choose, and state the choice in the summary.
- Ask for assistance when a tool, credential or service is missing.
- Never ask whether to run a gate, accept a partial result, or verify merged work.
- Put everything into one question, with options when the choices are known, and commit or
  save work in progress first.

The delegation prompt (native worker 3.15) changes its last sentence: when `argus-delegate`
reports `blocked`, the harness asks for assistance and names the executor, instead of ending
with a summary that reads as a completion.

An independent review is the exception. Its parent waits for it, so its prompt does not
offer questions, and an unclear point becomes a finding.

## 3.3 Waiting and the answer

This is unchanged from session continuity 3.2, up to the limit in 3.6. The claim, the container, the session and the
account leases stay; task timers stop; the answer arrives as a steer and starts the next turn.

- Claude, Codex and Agy resume their session. Muse starts fresh and gets the task, its last
  output and the answer.
- If the container dies while waiting, the task blocks on the open decision. Its next attempt
  finds the answer under **Clarifications**.

## 3.4 A question Argus refuses

| Answer from `/ask` | The worker |
| --- | --- |
| `already_paused` | Waits, as today. |
| `already_answered` | Gives the agent the earlier answer and continues the attempt. |
| `validation_failed` | Returns the message to the agent once, as today. |
| `stale_attempt`, `not_assignee`, `not_claimed` | Leaves the attempt, as today. |

`already_answered` is a defect today. The worker treats every other 409 as a lost claim, so it
drops a task that it still holds and the answer never reaches the agent. Reproduced on
2026-12-24 against the worker loop: after the 409 it released the account and claimed again.
It has no effect yet, because nothing asks. It must be fixed in the same change that turns
questions on.

## 3.5 A limit per attempt

An attempt may ask five questions, repeated ones included. The next one is not sent: the agent
is told to decide on its own, or to finish and report the affected acceptance items as
`pending`. If its next reply is a question again, the attempt fails as `worker_fail`. The
limit stops a loop of questions; it is a constant, not a setting.

## 3.6 An unanswered question gives the worker back

After 30 minutes without an answer the worker saves a checkpoint and gives the claim up. The
task moves to `blocked` on the same open decision, and a later answer returns it to `ready`.
The release does not use up one of the task's attempts. The next session starts from the
checkpoint and finds the answer under **Clarifications**; it has to read its way back in,
which is the price of not holding a worker, its container and its account lease overnight.
The 30 minutes are a constant, not a setting.

## 3.7 Who answers, and where it applies

- The orchestrator or a person may answer (`audience: any`, the server's default). The agent
  does not choose the audience. Assistance goes to the orchestrator's audience, as today.
- Questions are on for every project, with no setting. The rules in 3.2 and the limit in 3.5
  are the brakes.

# 4. Open Questions

None. The owner decided 3.6 and 3.7 on 2026-12-24.

# 5. Constraints

- The worker reads the question only from the harness's final reply, never from tool output,
  a delegate's report or a file.
- The question is shown in the inbox and, once answered, added to the task's text. The server
  stores both as sent, so the worker redacts credential-shaped text before it sends the
  question, with the redaction it already applies to the live log.
- The prompt text counts against every first turn, so it stays under about 150 words.
- The rules in 3.1 to 3.7 are the same for every engine. No adapter has its own form.

# 6. Implementation Consequences

- `sessions/engine.py`: read the envelope, send the guidance turn, emit
  a redacted
  `Directive("ask", ...)`, and add the rules to `build_prompt`; count questions per attempt.
- `loop.py`: handle `already_answered` as in 3.4.
- The release in 3.6: the server already turns any requeue of a claim paused on a
  question into `blocked` with the decision still open. What is missing is a truthful reason:
  a worker can only report `session_lost` today. The new reason must not use up one of the
  task's attempts. This is the only part that changes the API.
- Specs updated in the same change: native worker 3.10 and 3.15, session continuity 3.2 (which
  still describes the NanoClaw channel), and worker lifecycle 3.10, which still says that a
  question always blocks the task and releases its lease.
- No schema, MCP or dashboard change. The task views already show a claim that waits for
  an answer, and the inbox already answers it.

Tests, each at the lowest layer that fails today: envelope parsing (question, question with
checklist, missing text, quoted JSON), one engine session from question to resumed turn, one
fresh-session engine, `already_answered` in the loop, the limit, a steer that arrives
before the question is sent, and the release after the hold with its attempt count.

Order of work: the `already_answered` fix with its test, then the envelope and the prompt,
then the release after a hold.

## Verification boundary

Nothing here is built. Checked on 2026-12-24 by reading the code and with one throwaway test:
no engine emits `ask`, the pause and the answer steer work in the server and loop tests, and
`already_answered` makes the worker drop its task (3.4).
