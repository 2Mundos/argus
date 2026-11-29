# Repeat guard acceptance runner

`repeat_guard_acceptance.py` is an opt-in check that a real Claude model sees the
repeat-call reminder ([draft](../../../docs/drafts/2026-11-04.repeat-call-reminder.draft.md)).
It is not part of `make check` and never runs by default.

## Two kinds of evidence

- **Deterministic protocol evidence** (`tests/test_repeat_guard.py`,
  `tests/test_repeat_guard_acceptance.py`, `argus-milestone-relay.test.ts`): the real hook
  process, the relay file, the host relay and the runner against a scripted delegate.
  They prove the protocol (threshold 8 writes one `looping` record for the right task,
  attempt and run key; stale, malformed and cross-attempt lines change nothing; bounds
  hold). They say nothing about what a model reads.
- **Real-model evidence**: only a receipt from this runner with `"status": "passed"` and
  a `received_quote` that the model wrote on a `RECEIVED:` line.

## Prerequisites (checked in order, first failure stops the run)

1. `--real-worker` given (the opt-in; without it the receipt is `blocked`).
2. `argus-delegate` found (`--delegate`, default `argus-delegate` on `PATH`).
3. `ARGUS_MODEL_POLICY_FILE` exists.
4. The managed settings (`ARGUS_CLAUDE_MANAGED_SETTINGS`, default
   `/etc/claude-code/managed-settings.json`) register `repeat_guard.py`.
5. `argus-delegate claude --auth-probe` succeeds. This is the attempt-scoped
   authenticated surface: one metadata request, no model run. The runner does not guess
   environment variables, read credentials or log in, and does not retry a failed probe.
6. `--delegate-reminder-off PATH`: a delegate on a worker whose managed settings lack the
   hook, for the reminder-off arm. The hook cannot be switched off from a project or
   user setting, so there is no in-process way to build this arm. Its probe must pass too.

Any failure gives `status: "blocked"`, `blocked_at`, `reason`, no cells and exit code 3.
Nothing paid has run by then.

## Run

```bash
# On a worker where the delegate is authenticated (dry: blocked unless all prerequisites hold)
python3 integrations/nanoclaw/acceptance/repeat_guard_acceptance.py \
  --real-worker --delegate-reminder-off /path/to/off-worker/argus-delegate \
  --receipt /tmp/repeat-guard-receipt.json
```

If worker access is not available to the agent, an operator runs the same command on a
worker that has both delegates and sends back the receipt file. It is secret-free.

Bounds: 2 cases (`repeat-identical-bash`, `control-distinct-bash`) x 2 arms x
`--samples` (1 to 3, default 1) runs; `--timeout` per run (at most 600 s); `--total-timeout`
(at most 3600 s); quotes at most 500 characters; receipt at most 256 KiB. Each run uses a
temporary copy of the policy directory, so usage, model, log and milestone relay records
never reach the live attempt.

## Receipt

JSON, `schema: "argus.repeat-guard-acceptance"`, `version: 1`. Per cell: `kind`, `arm`,
`status` (`passed`, `failed`, `inconclusive`, `not_run`), `reason`, `received_observed`,
`received_quote` (the model's own `RECEIVED:` text, else `null`), `received_quote_withheld`
(true when the text looked like a credential), `looping_lines`, and `usage` (copied from the delegate report,
else `null`). A run passes when the reminder text appears exactly in the repeat case with
the reminder on. Exit codes: 0 passed, 1 failed or inconclusive, 3 blocked.
