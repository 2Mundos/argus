---
status: partial
created: 2026-11-13
updated: 2026-12-29
---

# Codex hook trust

# 1. Purpose and Scope

Codex skips a hook it does not trust. The worker's Codex harness therefore trusts exactly
the hook it wrote, by the hash Codex computed, and refuses the attempt when the guard is
not active. Codex is never started with a hook-trust bypass.

In scope: the Codex harness of the worker (`apps/worker/src/argus_worker/sessions/codex.py`)
and the [command guard](command-guard.spec.md) hook it registers.

# 2. Non-Goals

- Codex run as a delegated executor (`argus-delegate`): it reads its own config and
  hooks, and is not covered.
- Trusting hooks a project or a user adds: they stay untrusted, so Codex skips them.
- Changing the sandbox mode or approval policy.

# 3. Decisions Made

- **Hook written.** `~/.codex/hooks.json` in the session container holds the guard only
  (`python3 /usr/local/lib/argus/command_guard.py`, `PreToolUse`, matcher `Bash`).
- **Trust.** Before the first `codex exec` turn, `establish_hook_trust` calls `hooks/list`
  for the working directory, finds the guard by event, command, matcher, `source: user`
  and its `hooks.json` path, writes `hooks.state` with Codex's own `currentHash`
  (`config/batchWrite`) when it is `untrusted` or `modified`, and lists again.
- **Fails closed** (`env_guard_missing`, no turn starts): the guard script is missing from
  the image, `hooks/list` fails or reports errors, or the guard is not listed, is disabled,
  has an unknown trust status or hash, or is not `trusted` after the write.
- **RPC.** The trust step runs through `docker exec -i ... codex app-server --listen
  stdio://`, one process per call. Codex exits when stdin closes, so the exchange
  holds stdin open: send `initialize` (id 1), wait for its response, send
  `initialized`, send the request (id 2), and close stdin and reap the process only
  after the id 2 response (or a failure). Output is newline-delimited JSON; blank
  lines, non-JSON lines, notifications and other ids are skipped. The whole exchange
  is bounded by `RPC_TIMEOUT_S`, stderr is drained concurrently and only a bounded,
  sanitized tail appears in errors, and cancellation kills and reaps the child. It
  fails closed (`env_guard_missing`) on: exit or EOF before the response (including
  exit 0), a JSON-RPC error, a malformed or non-object response for the id, and a
   timeout.
- **Opt-out.** `ARGUS_COMMAND_GUARD=0|off` turns the guard off: the hook stays trusted and
  the script allows every command.
- **Rollback.** Revert the change and rebuild the agent image.

# 4. Open Questions

## Open items

- **No live Codex turn is proven**: that the shell tool reaches the hook as `Bash` and the
  deny is honoured. `hooks/list` and `config/batchWrite` were probed against the real
  0.162.1 app-server; the held-open exchange is tested only against an inert stand-in.
- **The operator acceptance runner does not run.** `make codex-security-acceptance`
  (`packages/worker-tools/security/acceptance.py`) still looks for the removed
  `integrations/nanoclaw` and exits 2, also with `--offline`. It has to be ported to the
  worker's harness or deleted.

# 5. Constraints

- No network and no clock reads in the trust step; it uses the app-server only.
- The guard rules stay in `command_guard.py`; this spec only registers and trusts it.

# 6. Implementation Consequences

- `apps/worker/src/argus_worker/sessions/codex.py`, `apps/worker/tests/sessions/test_codex.py`.

## Verification boundary

- Command: `uv run pytest -q -p no:cacheprovider apps/worker/tests/sessions/test_codex.py`
- Verified: trust selection, every refusal and the RPC exchange against a fake app-server.
- Not verified: a model turn, the guard's deny inside a live Codex session, any production
  node. The boundary is the container profile ([Codex sandbox
  profile](codex-sandbox-profile.spec.md)) plus the trusted hook.
