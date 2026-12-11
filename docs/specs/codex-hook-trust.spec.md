---
status: partial
created: 2026-11-13
updated: 2026-12-11
---

# Codex hook trust

# 1. Purpose and Scope

The upstream NanoClaw Codex provider starts `codex --dangerously-bypass-hook-trust
app-server` and sends `config: { bypass_hook_trust: true }` on every thread, so Codex
runs any hook without checking it. Argus removes the bypass and uses Codex's own hook
trust instead: the provider trusts exactly the hooks it wrote, by the hash Codex
computed, and refuses the query when a protection hook is not active.

In scope: the native Codex app-server provider in the NanoClaw agent runner
(`container/agent-runner/src/providers/codex-app-server.ts`), as installed by
`engines/install-engines.sh`, and the [command guard](command-guard.spec.md) and
memory `SessionStart` hooks it registers.

# 2. Non-Goals

- Codex run as a delegated executor (`argus-delegate`): it reads its own config and
  hooks, and is not covered.
- Trusting hooks a project or a user adds: they stay untrusted, so Codex skips them.
- Changing the provider's sandbox mode or approval policy.

# 3. Decisions Made

- **No bypass.** `patch-codex-hook-trust.py` removes `--dangerously-bypass-hook-trust`
  from `CODEX_APP_SERVER_ARGS` and `bypass_hook_trust` from the thread parameters, and
  updates the upstream test assertions that expected them. `verify-install.sh` fails an
  installed provider that still contains either string.
- **Hooks written.** `reconcileCodexHooksJson` adds the guard
  (`python3 /usr/local/lib/argus/command_guard.py`, `PreToolUse`, matcher `Bash`,
  timeout 10 s) once, keeping other entries, and registers the memory `SessionStart`
  hook it wrote as expected.
- **Trust.** Right after `initialize`, before any thread start or resume,
  `establishCodexHookTrust` (`overlays/codex-hook-trust.ts`) calls `hooks/list` for the
  working directory, finds each expected hook by event, command, matcher, `source:
  user` and the provider's `hooks.json` path, and writes `hooks.state` with one
  `config/batchWrite` (`mergeStrategy: upsert`, `{ "<key>": { trusted_hash } }`) for
  the ones not yet `trusted`. Hook keys contain the file path and its dots, so trust is
  written as one table, not through a dotted key path. It then lists again.
- **Fail closed.** The query is refused, with no thread and no model turn, when the
  guard script is missing from the image, `hooks/list` fails or reports errors, an
  expected hook is not listed, is disabled, has an unknown trust status or hash, or is
  not `trusted` after the write. Hooks that are not ours are reported and left
  untrusted.
- **Native worker RPC.** The native worker (`apps/worker`, `sessions/codex.py`)
  runs the same trust step through `docker exec -i ... codex app-server --listen
  stdio://`, one process per call. Codex exits when stdin closes, so the exchange
  holds stdin open: send `initialize` (id 1), wait for its response, send
  `initialized`, send the request (id 2), and close stdin and reap the process only
  after the id 2 response (or a failure). Output is newline-delimited JSON; blank
  lines, non-JSON lines, notifications and other ids are skipped. The whole exchange
  is bounded by `RPC_TIMEOUT_S`, stderr is drained concurrently and only a bounded,
  sanitized tail appears in errors, and cancellation kills and reaps the child. It
  fails closed (`env_guard_missing`) on: exit or EOF before the response (including
  exit 0), a JSON-RPC error, a malformed or non-object response for the id, and a
  timeout. The same trust validation applies as above.
- **Opt-out.** `ARGUS_COMMAND_GUARD=0|off` still turns the guard off: the hook stays
  trusted and the script allows every command. `install.sh` adds the variable to the
  Codex environment allowlist so it reaches the hook.
- **Upstream drift.** The patcher is idempotent, converges from a pristine, an
  installed or a repeated run, writes nothing on failure, and fails the install with
  "upstream shape changed" when an anchor it needs is missing.
- **Rollback.** Revert the change and reinstall the engines (`install-engines.sh` or
  an image rebuild); the upstream provider then runs with its bypass again.

# 4. Open Questions

## Open items

- A live Codex 0.162.1 model turn under this provider: that the shell tool reaches
  the hook as `Bash` and the deny is honoured. `hooks/list` and `config/batchWrite`
  were probed against the real 0.162.1 app-server; no model turn was run.
- Activation on a pool: it takes effect only after the agent image is rebuilt or the
  engines are reinstalled; live provider access is unverified.
- Installed-provider acceptance (`tests/e2e/installed-provider-e2e.ts`) is BLOCKED on
  the current execution pool: no `bwrap` on PATH, and `unshare -U` is denied. It needs a
  node that provides the `codex-bwrap` profile and an image digest; until it exits 0
  there, the installed provider is unproven.

- The native worker's held-open exchange is proven only against an inert local
  stand-in for the app-server. The operator-run probe against the released agent image
  is unverified, and no live Codex session has been proven.

# 5. Constraints

- No network and no clock reads in the trust step; it uses the app-server only.
- The guard rules stay in `command_guard.py`; this spec only registers and trusts it.

# 6. Implementation Consequences

- `integrations/nanoclaw/overlays/codex-hook-trust.ts` (+ `.test.ts`, bun:test)
- `integrations/nanoclaw/patch-codex-hook-trust.py`,
  `integrations/nanoclaw/tests/test_patch_codex_hook_trust.py`
- `integrations/nanoclaw/tests/e2e/installed-provider-e2e.ts`,
  `installed-provider-preflight.ts` (+ `.test.ts`), `mock_responses_provider.py`
- `deploy/worker-agent/engines/install-engines.sh` copies the overlay and runs the
  patcher after `patch-codex-cli-path.py`.
- `integrations/nanoclaw/install.sh` (env allowlist),
  `packages/worker-tools/security/scripts/verify-install.sh` (no-bypass check).
- `packages/worker-tools/security/acceptance.py` (+
  `integrations/nanoclaw/tests/test_security_acceptance.py`): unified operator
  acceptance with the sandbox profile runner; `make codex-security-acceptance`.

## Verification boundary

- **Operator entry point:** `make codex-security-acceptance` →
  `packages/worker-tools/security/acceptance.py`. One runner proves (or honestly
  blocks) the sandbox profile **and** the trusted guard hook together. Layers:
  - **Deterministic** (`--offline`, CI-safe): `bun test overlays/codex-hook-trust.test.ts
    tests/e2e/installed-provider-preflight.test.ts`; `pytest
    tests/test_patch_codex_hook_trust.py`; offline profile validation when tools exist;
    digest pinning; observed agreement with
    `installed-provider-preflight.ts`; `provider-source` (same
    `providerSourceProblems` rule — no bypass strings, imports and calls
    `establishCodexHookTrust`; needs `--runner-root`, else `pending`);
    `profiles-match-provenance` (profile file sha256 vs `PROVENANCE.md`; mismatch is
    `failed`). These do **not** prove runtime safety.
  - **Runtime**: `tests/e2e/installed-provider-e2e.ts` (needs `--runner-root` and a
    `sha256:…` digest) and `security/scripts/probe.sh` (needs docker, loaded profile,
    **both** `--image REF` and `--image-digest sha256:…`). Before the probe the runner
    observes `docker image inspect … RepoDigests` and requires the digest; a mismatch
    is `failed` (probe not run), never a pass. Missing `--image` leaves the probe
    `pending`. Receipt runtime fields (`sandboxProbe`, `installedProviderE2e`,
    `hookTrustE2e`) are `null` when not executed, else `{status, detail}`. A runtime
    check is never `passed` on deterministic evidence alone.
  - **Local-runtime** (`hook-trust-e2e`): `bun tests/e2e/codex-hook-trust-e2e.ts` from
    `integrations/nanoclaw` (non-offline only; needs `codex` and `bun` on PATH). It
    proves the guard hook denies inside a real codex app-server in this worktree; it
    does **not** prove the installed provider and does **not** prove the sandbox
    profile. Pass requires process exit 0 and JSON `okTxt: true` /
    `negativeMarker: false`; a denial failure is a `failed` receipt. Missing tools or
    `--offline` leaves it `pending` with the operator action.
- Verified: the patcher on excerpts (pristine, after `patch-codex-cli-path.py`,
  repeated, each changed anchor fails without writing) and on a copy of the real
  installed runner, whose Codex provider tests then pass as before; trust selection
  and every refusal against a fake app-server, including a `modified` hook re-trusted
  only by Codex's `currentHash`, an unusable hash, an unknown trust status, a command
  one character off, a user hook from another `hooks.json`, and a worker environment
  (`HOME`, `CODEX_HOME`, `ARGUS_COMMAND_GUARD`) that cannot replace a missing guard
  script; the `hooks.state` write turning a hook `trusted` on a real 0.162.1
  app-server; pure logic of `acceptance.py` under an injected probe.
- `tests/e2e/codex-hook-trust-e2e.ts` (scheduled by the unified runner as
  `hook-trust-e2e`, layer `local-runtime`) spawns `codex app-server` itself and calls
  the overlay directly. It is evidence about Codex in this worktree, not about the
  installed provider or the sandbox profile.
- Installed-provider acceptance (also scheduled by the unified runner): 
  `ARGUS_IMAGE_DIGEST=sha256:… bun tests/e2e/installed-provider-e2e.ts <runner-root>
  [--out receipt.json]`, where `<runner-root>` is `container/agent-runner` of an
  installed NanoClaw (the live `/app` is refused). It first measures isolation from
  `/proc/self/status`, `/proc/self/attr/current` and `command -v bwrap`, never from
  worker environment flags, and exits 3 (`blocked`) before any model work unless
  `bwrap` is on PATH, `CapEff` is 0 (the profile's `--cap-drop=ALL`), `NoNewPrivs` is
  1, a seccomp filter is active, the digest is `sha256:…` and the uid is not 0. It then
  checks that the installed provider source has no bypass string and imports and calls
  `establishCodexHookTrust`, and drives that provider module itself (spawn,
  `initialize` with trust, thread, turn) against `mock_responses_provider.py` on
  loopback: a benign command must run, and `mkfs --version; touch NEGATIVE_MARKER`
  (harmless even if run) must be denied by the guard, leaving no marker. The JSON
  receipt holds no credentials; fields not measured are `null`.
- BLOCKED, not passed: on the current execution pool live acceptance exits 3 (no
  `bwrap`, no `docker`, no `apparmor_parser`; `CapEff` 0 and `unshare -U` denied, so
  `bwrap` could not start anyway). Profile v2 has still never been loaded. Not
  verified: a model turn under the installed provider, the guard's deny inside a live
  Codex session, a rebuilt agent image. Nothing here authorizes deploy or activation.
- Not claimed: the provider keeps upstream's `CODEX_SANDBOX_MODE =
  'danger-full-access'` and `CODEX_APPROVAL_POLICY = 'never'`; the patcher test only
  shows they are retained. They are not protection. The boundary is the container
  profile ([Codex sandbox profile](codex-sandbox-profile.spec.md): seccomp, AppArmor,
  dropped capabilities) plus the trusted guard hook.
- Activation: rebuild the agent image or rerun `install-engines.sh`. Rollback: revert
  the change and reinstall the engines.
