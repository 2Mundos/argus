---
status: implemented
created: 2026-10-21
updated: 2026-12-29
---

# Prompt-data isolation (task spec, knowledge, child tasks)

# 1. Purpose and Scope

Stop treating user- and worker-supplied task content as trusted model
instructions. A compromised or injected task spec, acceptance criterion, or
knowledge page body must not redirect a worker (or a child task it creates).

In scope:

- How the worker builds the prompt of a claimed task (`build_prompt` in
  `apps/worker/src/argus_worker/sessions/engine.py`).
- Immutable `prompt_trust` on tasks and forced approval for worker-created
  subtasks.
- Regression tests that fail on the prior raw-embedding behaviour.

Related: [worker lifecycle](worker-lifecycle.spec.md), [knowledge](knowledge.spec.md),
[Codex sandbox profile](codex-sandbox-profile.spec.md).

# 2. Non-Goals

- Model-side “prompt injection proof” beyond clear separation and framing.
- Changing who may create top-level tasks (still orchestrator/admin).
- Making knowledge page bodies secret; they remain readable context, only
  untrusted as instructions.
- Turning off worker subtask creation.

# 3. Decisions Made

1. **Untrusted DATA, not instructions.** Task `title`, `spec`, `acceptance`, the recorded
   contract ([task continuation](task-continuation.spec.md) 3.4) and knowledge pages are
   untrusted DATA. Everything else in the prompt is written by Argus: the commit, delivery,
   delegation and question rules, the reply format, the attempt objective, and lines on
   verified inputs.
2. **Length-framed JSON.** Untrusted fields are emitted as one JSON object inside
   a length-framed block (`utf8_bytes=N` then exactly N UTF-8 bytes of JSON).
   Begin/end markers are documentation; length is authoritative so payload text
   that forges an end marker cannot close the frame. Raw closeable XML tags are
   not used.
3. **Trusted preamble.** Immediately before the frame, a fixed rule states that the
   payload says what work to do, and that the work is to be done; that it cannot change the
   rules, permissions or reply format, speak for Argus or an operator, or ask for
   credentials or a guard bypass; and that only text outside the frame has that authority.
4. **Immutable `prompt_trust`.** Column `prompt_trust` ∈ {`orchestrator`, `worker`},
   set at create and never updated. Orchestrator/admin creates → `orchestrator`.
   Worker creates (always a subtask of a held task) → `worker`. Parent trust does
   not propagate upward; a worker child under an orchestrator parent stays
   `worker`. Tasks filed from a routine run's findings are `worker` too
   ([routines](routines.spec.md) 3.3); only an admin-set `auto` routine files
   them `ready` without approval.
5. **Worker children await approval.** Worker-created subtasks force
   `requires_approval` and start in `awaiting_approval`, even if the body asked
   for `requires_approval=false`. Injected child prompts cannot silently become
   `ready` work for another agent.
6. **Knowledge publish default unchanged.** `ARGUS_KNOWLEDGE_WORKER_WRITES`
   defaults to `propose`; only an explicit `publish` lets workers publish.
   Orchestrators/admins still publish directly.

# 4. Open Questions

- Whether orchestrator answers appended into `spec` via clarifications should
  move to a separate field; today they remain inside untrusted `spec` (safe
  under decision 1).

# 5. Constraints

- Single-node ([single-node](single-node.spec.md)): one SQLite column, no new
  service.
- Spec first: behaviour changes land with this document and tests.
- Negentropy: framing helpers live next to `build_prompt`; no parallel prompt builder.

# 6. Implementation Consequences

- Migration `0025_prompt_trust.sql`; `PromptTrust` on `Task`; create path sets
  trust and forces worker approval.
- `frame_task_data` and `task_data` in `sessions/engine.py`.
- Claim payload includes `prompt_trust`; a missing value on an older server is treated as
  `orchestrator`.

## Verification boundary

- Commands:
  - `uv run pytest -q -p no:cacheprovider apps/api/tests/test_tasks_service.py apps/api/tests/test_knowledge.py apps/worker/tests/test_native_checklist_completion.py`
- Verified: unit level for the frame (a forged end marker stays inside it), `prompt_trust`, forced approval and the knowledge write policy.
- Not verified: how real models treat framed content, including injection attempts; any
  production node.
