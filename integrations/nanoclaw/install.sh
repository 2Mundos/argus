#!/usr/bin/env bash
# Install the Argus channel into a NanoClaw checkout.
#   integrations/nanoclaw/install.sh /path/to/nanoclaw
# Idempotent: copies the channel, its tests and the wiring script, and appends
# one import to the channels barrel if it is not there yet. NanoClaw has no
# plugin loader, so this file copy is the installation.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
tools="$here/../../packages/worker-tools"  # Argus-owned in-container tools (moved out of this directory)
engines="$here/../../deploy/worker-agent/engines"  # shared engine install scripts and tools-layer build
target="${1:?usage: install.sh /path/to/nanoclaw}"
[ -f "$target/src/channels/index.ts" ] || { echo "not a NanoClaw checkout: $target" >&2; exit 1; }

mkdir -p "$target/dist/channels"
for dir in "$target/src/channels" "$target/dist/channels"; do
  cp "$tools/engines/model-policy.mjs" "$tools/engines/model-policy.defaults.json" "$dir/"
done
cp "$tools/engines/model-policy.d.mts" "$target/src/channels/"
cp "$here/argus.ts" "$target/src/channels/argus.ts"
cp "$here/argus-quota-resume.ts" "$target/src/channels/argus-quota-resume.ts"
cp "$here/argus-quota-resume.test.ts" "$target/src/channels/argus-quota-resume.test.ts"
cp "$here/argus-chat.ts" "$target/src/channels/argus-chat.ts"
cp "$here/argus-chat.test.ts" "$target/src/channels/argus-chat.test.ts"
cp "$here/argus-local-forward.ts" "$target/src/channels/argus-local-forward.ts"
cp "$here/argus-local-forward.test.ts" "$target/src/channels/argus-local-forward.test.ts"
cp "$here/argus-accounts.ts" "$target/src/channels/argus-accounts.ts"
cp "$here/argus-git-identity.ts" "$target/src/channels/argus-git-identity.ts"
cp "$here/argus-git-identity.test.ts" "$target/src/channels/argus-git-identity.test.ts"
cp "$here/argus-forge-review.ts" "$target/src/channels/argus-forge-review.ts"
cp "$here/argus-delivery-process.ts" "$target/src/channels/argus-delivery-process.ts"
cp "$here/argus-forge-review.test.ts" "$target/src/channels/argus-forge-review.test.ts"
cp "$here/argus-merge-auth.ts" "$target/src/channels/argus-merge-auth.ts"
cp "$here/argus-merge-auth.test.ts" "$target/src/channels/argus-merge-auth.test.ts"
cp "$here/argus-usage-relay.ts" "$target/src/channels/argus-usage-relay.ts"
cp "$here/argus-usage-relay.test.ts" "$target/src/channels/argus-usage-relay.test.ts"
cp "$here/argus-fenced-relay.ts" "$target/src/channels/argus-fenced-relay.ts"
cp "$here/argus-fenced-relay.test.ts" "$target/src/channels/argus-fenced-relay.test.ts"
cp "$here/argus-milestone-relay.ts" "$target/src/channels/argus-milestone-relay.ts"
cp "$here/argus-milestone-relay.test.ts" "$target/src/channels/argus-milestone-relay.test.ts"
cp "$here/argus-pr-urls.ts" "$target/src/channels/argus-pr-urls.ts"
cp "$here/argus-pr-urls.test.ts" "$target/src/channels/argus-pr-urls.test.ts"
rm -f "$target/src/channels"/argus-single-layer{,.test}.ts
rm -f "$target/dist/channels"/argus-single-layer{,.test}.{js,js.map,d.ts,d.ts.map}
cp "$here/argus-pr-relay.test.ts" "$target/src/channels/argus-pr-relay.test.ts"
cp "$here/argus-provisional-usage-relay.ts" "$target/src/channels/argus-provisional-usage-relay.ts"
cp "$here/argus-provisional-usage-relay.test.ts" "$target/src/channels/argus-provisional-usage-relay.test.ts"
cp "$here/argus-changes-relay.ts" "$target/src/channels/argus-changes-relay.ts"
# argus-task attach and knowledge write bridges (task-helpers spec 3.10, 3.11): the host side of
# the worker's artifact upload and page write, over one shared file-bridge engine.
cp "$here/argus-spool-relay.ts" "$target/src/channels/argus-spool-relay.ts"
cp "$here/argus-attach-relay.ts" "$target/src/channels/argus-attach-relay.ts"
cp "$here/argus-knowledge-relay.ts" "$target/src/channels/argus-knowledge-relay.ts"
cp "$here/argus-command-blocked.ts" "$target/src/channels/argus-command-blocked.ts"
cp "$here/argus-changes-relay.test.ts" "$target/src/channels/argus-changes-relay.test.ts"
cp "$here/argus-command-blocked.test.ts" "$target/src/channels/argus-command-blocked.test.ts"
cp "$here/argus-workspace.ts" "$target/src/channels/argus-workspace.ts"
# The one polling wait the channel tests share (test-hygiene lint draft).
cp "$here/argus-test-until.ts" "$target/src/channels/argus-test-until.ts"
# argus-task file channel (task-helpers spec 3.4): steer marker and waiting milestone.
cp "$here/argus-task-signals.ts" "$target/src/channels/argus-task-signals.ts"
cp "$here/argus-task-signals.test.ts" "$target/src/channels/argus-task-signals.test.ts"
cp "$here/argus-workspace.test.ts" "$target/src/channels/argus-workspace.test.ts"
cp "$here/argus-workspace-recovery.ts" "$target/src/channels/argus-workspace-recovery.ts"
cp "$here/argus-workspace-recovery.test.ts" "$target/src/channels/argus-workspace-recovery.test.ts"
# Task inputs (task-inputs spec): materialized by the channel, never by the container.
cp "$here/argus-inputs.ts" "$target/src/channels/argus-inputs.ts"
cp "$here/argus-inputs.test.ts" "$target/src/channels/argus-inputs.test.ts"
cp "$here/argus-integrations.ts" "$target/src/channels/argus-integrations.ts"
# The gateway route probe (integrations spec 3.6, "Gateway path").
cp "$here/argus-integrations-route.ts" "$target/src/channels/argus-integrations-route.ts"
# The MCP broker (integrations spec 3.6, MCP broker).
cp "$here/argus-integrations-mcp.ts" "$target/src/channels/argus-integrations-mcp.ts"
cp "$here/argus-integrations-mcp.test.ts" "$target/src/channels/argus-integrations-mcp.test.ts"
cp "$here/argus-integrations.test.ts" "$target/src/channels/argus-integrations.test.ts"
cp "$here/argus-integrations-channel.test.ts" "$target/src/channels/argus-integrations-channel.test.ts"
cp "$here/argus-task-inputs.e2e.test.ts" "$target/src/channels/argus-task-inputs.e2e.test.ts"
cp "$here/argus-checkpoint.ts" "$target/src/channels/argus-checkpoint.ts"
cp "$here/argus-checkpoint.test.ts" "$target/src/channels/argus-checkpoint.test.ts"
cp "$here/argus-repo-preflight.ts" "$target/src/channels/argus-repo-preflight.ts"
cp "$here/argus-repo-preflight.test.ts" "$target/src/channels/argus-repo-preflight.test.ts"
cp "$here/argus-repo-preflight.docker.test.ts" "$target/src/channels/argus-repo-preflight.docker.test.ts"
# Command guard presence check (command-guard spec 3): the channel imports it at claim.
cp "$here/argus-guard.ts" "$target/src/channels/argus-guard.ts"
cp "$here/argus-guard.test.ts" "$target/src/channels/argus-guard.test.ts"
# The guard test asserts the shipped manifest registers the hook; keep the pair together.
mkdir -p "$target/src/channels/engines"
cp "$tools/engines/claude-managed-settings.json" "$target/src/channels/engines/claude-managed-settings.json"
cp "$here/argus.test.ts" "$target/src/channels/argus.test.ts"
# Unknown steer outcomes (task steering spec 3.3-3.6), run by scripts/steer-unknown-e2e.sh.
cp "$here/argus-steer-unknown.e2e.test.ts" "$target/src/channels/argus-steer-unknown.e2e.test.ts"
cp "$here/argus-accounts.test.ts" "$target/src/channels/argus-accounts.test.ts"
cp "$here/argus-runtime.test.ts" "$target/src/channels/argus-runtime.test.ts"
# The quota patterns' shared fixture (Argus's packages/core), read by argus-accounts.test.ts.
cp "$here/../../packages/core/tests/fixtures/quota-notices.json" "$target/src/channels/argus-quota-notices.json"
cp "$here/argus-gitea-lease.test.ts" "$target/src/channels/argus-gitea-lease.test.ts"
# The continuation contract tests and the real-API claims they render (task continuation spec).
cp "$here/argus-continuation.test.ts" "$target/src/channels/argus-continuation.test.ts"
cp "$here/argus-continuation-observe.ts" "$target/src/channels/argus-continuation-observe.ts"
cp "$here/argus-continuation-observe.test.ts" "$target/src/channels/argus-continuation-observe.test.ts"
# Reply fencing: output of an earlier task never applies to the task claimed next.
cp "$here/argus-reply-fence.test.ts" "$target/src/channels/argus-reply-fence.test.ts"
cp "$here/argus-stall-causes.test.ts" "$target/src/channels/argus-stall-causes.test.ts"
cp "$here/argus-auto-resume.test.ts" "$target/src/channels/argus-auto-resume.test.ts"
cp "$here/argus-stderr-tail.ts" "$target/src/channels/argus-stderr-tail.ts"
cp "$here/argus-stderr-tail.test.ts" "$target/src/channels/argus-stderr-tail.test.ts"
cp "$here/argus-oom.test.ts" "$target/src/channels/argus-oom.test.ts"
cp "$here/argus-claim-isolation.test.ts" "$target/src/channels/argus-claim-isolation.test.ts"
mkdir -p "$target/src/channels/fixtures"
rm -rf "$target/src/channels/fixtures/continuation"
cp -r "$tools/fixtures/continuation" "$target/src/channels/fixtures/continuation"
# Chat framing shared with the built-in orchestrator (builtin-orchestrator spec 3.5).
rm -rf "$target/src/channels/fixtures/chat-framing"
cp -r "$tools/fixtures/chat-framing" "$target/src/channels/fixtures/chat-framing"
# Merge decisions shared with the API read (worker lifecycle spec 3.7).
rm -rf "$target/src/channels/fixtures/delivery-process"
cp -r "$tools/fixtures/delivery-process" "$target/src/channels/fixtures/delivery-process"
rm -rf "$target/src/channels/fixtures/merge-decision"
cp -r "$tools/fixtures/merge-decision" "$target/src/channels/fixtures/merge-decision"
cp "$here/argus-codex-stub.ts" "$target/src/gateway-providers/argus-codex-stub.ts"
cp "$here/argus-codex-stub.test.ts" "$target/src/gateway-providers/argus-codex-stub.test.ts"
cp "$here/argus-cursor-stub.ts" "$target/src/gateway-providers/argus-cursor-stub.ts"
cp "$here/argus-cursor-stub.test.ts" "$target/src/gateway-providers/argus-cursor-stub.test.ts"
cp "$here/argus-copilot-stub.ts" "$target/src/gateway-providers/argus-copilot-stub.ts"
cp "$here/argus-copilot-stub.test.ts" "$target/src/gateway-providers/argus-copilot-stub.test.ts"
cp "$here/argus-agy-stub.ts" "$target/src/gateway-providers/argus-agy-stub.ts"
cp "$here/argus-agy-stub.test.ts" "$target/src/gateway-providers/argus-agy-stub.test.ts"
cp "$here/argus-muse-stub.ts" "$target/src/gateway-providers/argus-muse-stub.ts"
cp "$here/argus-opencode-stub.ts" "$target/src/gateway-providers/argus-opencode-stub.ts"
cp "$here/argus-opencode-stub.test.ts" "$target/src/gateway-providers/argus-opencode-stub.test.ts"
cp "$here/argus-claude-stub.ts" "$target/src/gateway-providers/argus-claude-stub.ts"
cp "$here/argus-claude-stub.test.ts" "$target/src/gateway-providers/argus-claude-stub.test.ts"
cp "$tools/engines/anthropic-redirect.mjs" "$target/src/gateway-providers/anthropic-redirect.mjs"
mkdir -p "$target/src/gateway-providers/engines" "$target/dist/gateway-providers/engines"
# cp takes one destination: copy into each directory separately.
for dir in "$target/src/gateway-providers/engines" "$target/dist/gateway-providers/engines"; do
  cp "$tools/engines/account-settings.mjs" "$tools/engines/anthropic-openai-bridge.mjs" "$dir/"
  cp "$tools/engines/opencode-gateway.mjs" "$dir/"
done
cp "$tools/engines/anthropic-openai-bridge.d.mts" "$target/src/gateway-providers/engines/"
cp "$tools/engines/opencode-gateway.d.mts" "$target/src/gateway-providers/engines/"
cp "$here/argus-local-harness.ts" "$target/src/gateway-providers/argus-local-harness.ts"
cp "$here/argus-local-harness.test.ts" "$target/src/gateway-providers/argus-local-harness.test.ts"
cp "$here/argus-custom-harness.ts" "$target/src/gateway-providers/argus-custom-harness.ts"
cp "$here/argus-custom-harness.test.ts" "$target/src/gateway-providers/argus-custom-harness.test.ts"
cp "$here/argus-custom-bridge.ts" "$target/src/gateway-providers/argus-custom-bridge.ts"
cp "$here/argus-custom-bridge.test.ts" "$target/src/gateway-providers/argus-custom-bridge.test.ts"
# The harness and forwarder import "./engines/anthropic-redirect.mjs" (repo layout); give both
# installed directories that path, with types for tsc and the runtime copy in dist/.
for dir in channels gateway-providers; do
  mkdir -p "$target/src/$dir/engines" "$target/dist/$dir/engines"
  cp "$tools/engines/anthropic-redirect.mjs" "$target/src/$dir/engines/anthropic-redirect.mjs"
  cp "$tools/engines/anthropic-redirect.mjs" "$target/dist/$dir/engines/anthropic-redirect.mjs"
  cp "$tools/engines/anthropic-redirect.d.mts" "$target/src/$dir/engines/anthropic-redirect.d.mts"
  cp "$tools/engines/opencode-gateway.mjs" "$target/src/$dir/engines/"
  cp "$tools/engines/opencode-gateway.d.mts" "$target/src/$dir/engines/"
  cp "$tools/engines/opencode-gateway.mjs" "$target/dist/$dir/engines/"
done
# The channel imports the harness helpers from its own directory.
printf '%s\n' "export * from '../gateway-providers/argus-local-harness.js';" > "$target/src/channels/argus-local-harness.ts"
for mod in argus-custom-harness argus-custom-bridge; do
  printf '%s\n' "export * from '../gateway-providers/$mod.js';" > "$target/src/channels/$mod.ts"
done
# ...and the custom bridge reaches the channel's Strata forwarder from its own.
printf '%s\n' "export * from '../channels/argus-local-forward.js';" > "$target/src/gateway-providers/argus-local-forward.ts"
# ...and the OneCLI hook reads the session's integration MCP hosts (argus-integrations.ts).
printf '%s\n' "export * from '../channels/argus-integrations.js';" > "$target/src/gateway-providers/argus-integrations.ts"
cp "$here/argus-onecli-git-ca.ts" "$target/src/gateway-providers/argus-onecli-git-ca.ts"
cp "$here/argus-onecli-git-ca.test.ts" "$target/src/gateway-providers/argus-onecli-git-ca.test.ts"
cp "$here/argus-startup-order.test.ts" "$target/src/channels/argus-startup-order.test.ts"
cp "$here/argus-onecli-preflight-lease.test.ts" "$target/src/gateway-providers/argus-onecli-preflight-lease.test.ts"
cp "$here/onecli-path-match.ts" "$target/src/gateway-providers/onecli-path-match.ts"
mkdir -p "$target/src/gateway-providers/fixtures"
cp -r "$tools/fixtures/cursor-gateway" "$target/src/gateway-providers/fixtures/"
cp "$here/init-argus-agent.ts" "$target/scripts/init-argus-agent.ts"
# Shared helper (also exercised by offline installer tests).
bash "$engines/install-gitea-api.sh" copy-nanoclaw "$target"
bash "$engines/install-gitea-api.sh" patch-nanoclaw-dockerfile "$target"

barrel="$target/src/channels/index.ts"
if ! grep -q "import './argus.js';" "$barrel"; then
  printf "\n// Argus fleet worker channel (integrations/nanoclaw in the Argus repo).\nimport './argus.js';\n" >> "$barrel"
  echo "added the import to $barrel"
fi
# The Codex sentinel auth.json must name the real workspace (argus-codex-stub.ts).
onecli_ts="$target/src/gateway-providers/onecli.ts"
if [ -f "$onecli_ts" ] && ! grep -q "argus-codex-stub" "$onecli_ts"; then
  python3 - "$onecli_ts" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
s = s.replace("import { DATA_DIR } from '../config.js';", "import { DATA_DIR } from '../config.js';\nimport { codexAccountId, withMirroredCodexAccount } from './argus-codex-stub.js';", 1)
old = "  const config = await onecli.getContainerConfig({ agent: input.key.agentGroupId });"
new = "  const config = await withMirroredCodexAccount(\n    await onecli.getContainerConfig({ agent: input.key.agentGroupId }),\n    async () => (onecliUrl ? codexAccountId(onecliUrl, onecliApiKey, input.key.agentGroupId) : null),\n  );"
assert old in s and "argus-codex-stub" in s
open(p, "w").write(s.replace(old, new, 1))
PY
  echo "patched $onecli_ts (codex stub)"
fi
if [ -f "$onecli_ts" ] && ! grep -q "withCursorDelegateRuntime" "$onecli_ts"; then
  python3 - "$onecli_ts" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
needle = "import { codexAccountId, withMirroredCodexAccount } from './argus-codex-stub.js';"
assert needle in s, "run install after the codex stub hook is present"
if "argus-cursor-stub" not in s:
    s = s.replace(
        needle,
        needle
        + "\nimport { cursorExecutorAssigned, withCursorDelegateRuntime } from './argus-cursor-stub.js';",
        1,
    )
candidates = [
    """  const config = augmentCursorContainerConfig(await withMirroredCodexAccount(
    await onecli.getContainerConfig({ agent: input.key.agentGroupId }),
    async () => (onecliUrl ? codexAccountId(onecliUrl, onecliApiKey, input.key.agentGroupId) : null),
  ));""",
    """  const config = await withMirroredCodexAccount(
    await onecli.getContainerConfig({ agent: input.key.agentGroupId }),
    async () => (onecliUrl ? codexAccountId(onecliUrl, onecliApiKey, input.key.agentGroupId) : null),
  );""",
]
new = """  const config = await withCursorDelegateRuntime(
    await withMirroredCodexAccount(
      await onecli.getContainerConfig({ agent: input.key.agentGroupId }),
      async () => (onecliUrl ? codexAccountId(onecliUrl, onecliApiKey, input.key.agentGroupId) : null),
    ),
    async () =>
      onecliUrl
        ? cursorExecutorAssigned(onecliUrl, onecliApiKey, input.key.agentGroupId)
        : false,
  );"""
for old in candidates:
    if old in s:
        s = s.replace(old, new, 1)
        break
else:
    raise SystemExit("onecli.ts: no codex container-config hook found to wrap")
assert "withCursorDelegateRuntime" in s
open(p, "w").write(s)
PY
  echo "patched $onecli_ts (cursor delegate runtime)"
fi
# Claude Code strips CLAUDE_CODE_OAUTH_TOKEN from its tool subprocesses: hand the gateway's
# sentinel (never a real token) to argus-delegate through a read-only stub (argus-claude-stub.ts).
if [ -f "$onecli_ts" ] && ! grep -q "withClaudeDelegateRuntime" "$onecli_ts"; then
  python3 - "$onecli_ts" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
needle = "import { cursorExecutorAssigned, withCursorDelegateRuntime } from './argus-cursor-stub.js';"
assert needle in s, "run install after the cursor delegate hook is present"
s = s.replace(needle, needle + "\nimport { withClaudeDelegateRuntime } from './argus-claude-stub.js';", 1)
old_head = "  const config = await withCursorDelegateRuntime("
old_tail = "        : false,\n  );\n  log.info('OneCLI gateway applied'"
assert old_head in s and old_tail in s, "onecli.ts ensureSession shape changed upstream"
s = s.replace(old_head, "  const config = withClaudeDelegateRuntime(await withCursorDelegateRuntime(", 1)
s = s.replace(old_tail, "        : false,\n  ));\n  log.info('OneCLI gateway applied'", 1)
open(p, "w").write(s)
PY
  echo "patched $onecli_ts (Claude delegate sentinel stub)"
fi
if [ -f "$onecli_ts" ] && ! grep -q "withLocalHarnessRuntimeForGroup" "$onecli_ts"; then
  python3 - "$onecli_ts" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
needle = "import { withClaudeDelegateRuntime } from './argus-claude-stub.js';"
assert needle in s, "run install after the Claude delegate hook is present"
s = s.replace(
    needle,
    needle + "\nimport { withLocalHarnessRuntimeForGroup } from './argus-local-harness.js';",
    1,
)
old = "  const config = withClaudeDelegateRuntime(await withCursorDelegateRuntime("
new = "  const config = await withLocalHarnessRuntimeForGroup(withClaudeDelegateRuntime(await withCursorDelegateRuntime("
assert old in s, "onecli.ts ensureSession shape changed upstream"
s = s.replace(old, new, 1)
old_tail = "        : false,\n  ));\n  log.info('OneCLI gateway applied'"
new_tail = "        : false,\n  )), DATA_DIR, input.key.agentGroupId);\n  log.info('OneCLI gateway applied'"
assert old_tail in s, "onecli.ts ensureSession tail changed upstream"
open(p, "w").write(s.replace(old_tail, new_tail, 1))
PY
  echo "patched $onecli_ts (local Strata harness env)"
fi
if [ -f "$onecli_ts" ] && ! grep -q "withCopilotDelegateRuntime" "$onecli_ts"; then
  python3 - "$onecli_ts" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
needle = "import { withLocalHarnessRuntimeForGroup } from './argus-local-harness.js';"
assert needle in s, "run install after the local harness hook is present"
s = s.replace(
    needle,
    needle + "\nimport { copilotExecutorAssigned, withCopilotDelegateRuntime } from './argus-copilot-stub.js';",
    1,
)
old_head = "  const config = await withLocalHarnessRuntimeForGroup(withClaudeDelegateRuntime(await withCursorDelegateRuntime("
old_tail = "  )), DATA_DIR, input.key.agentGroupId);\n  log.info('OneCLI gateway applied'"
assert old_head in s and old_tail in s, "onecli.ts ensureSession shape changed upstream"
s = s.replace(old_head, "  const config = await withCopilotDelegateRuntime(await withLocalHarnessRuntimeForGroup(withClaudeDelegateRuntime(await withCursorDelegateRuntime(", 1)
s = s.replace(
    old_tail,
    "  )), DATA_DIR, input.key.agentGroupId), async () =>\n      onecliUrl ? copilotExecutorAssigned(onecliUrl, onecliApiKey, input.key.agentGroupId) : false);\n  log.info('OneCLI gateway applied'",
    1,
)
open(p, "w").write(s)
PY
  echo "patched $onecli_ts (Copilot delegate sentinel env)"
fi
if [ -f "$onecli_ts" ] && ! grep -q "withOpencodeDelegateRuntime" "$onecli_ts"; then
  python3 - "$onecli_ts" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
needle = "import { copilotExecutorAssigned, withCopilotDelegateRuntime } from './argus-copilot-stub.js';"
assert needle in s, "run install after the Copilot delegate hook is present"
s = s.replace(needle, needle + "\nimport { opencodeExecutorAssigned, withOpencodeDelegateRuntime } from './argus-opencode-stub.js';", 1)
head = "  const config = await withCopilotDelegateRuntime("
tail = "onecliUrl ? copilotExecutorAssigned(onecliUrl, onecliApiKey, input.key.agentGroupId) : false);"
assert head in s and tail in s, "onecli.ts ensureSession shape changed upstream"
s = s.replace(head, "  const config = await withOpencodeDelegateRuntime(await withCopilotDelegateRuntime(", 1)
s = s.replace(tail, tail[:-2] + "), async () =>\n      onecliUrl ? opencodeExecutorAssigned(onecliUrl, onecliApiKey, input.key.agentGroupId) : false);", 1)
open(p, "w").write(s)
PY
fi
if [ -f "$onecli_ts" ] && ! grep -q "withAgyDelegateRuntime" "$onecli_ts"; then
  python3 - "$onecli_ts" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
needle = "import { opencodeExecutorAssigned, withOpencodeDelegateRuntime } from './argus-opencode-stub.js';"
assert needle in s, "run install after the OpenCode delegate hook is present"
s = s.replace(needle, needle + "\nimport { agyExecutorAssigned, withAgyDelegateRuntime } from './argus-agy-stub.js';", 1)
head = "  const config = await withOpencodeDelegateRuntime("
tail = "onecliUrl ? opencodeExecutorAssigned(onecliUrl, onecliApiKey, input.key.agentGroupId) : false);"
assert head in s and tail in s, "onecli.ts ensureSession shape changed upstream"
s = s.replace(head, "  const config = await withAgyDelegateRuntime(await withOpencodeDelegateRuntime(", 1)
s = s.replace(tail, tail[:-2] + "), async () =>\n      onecliUrl ? agyExecutorAssigned(onecliUrl, onecliApiKey, input.key.agentGroupId) : null);", 1)
open(p, "w").write(s)
PY
  echo "patched $onecli_ts (Antigravity delegate sentinel runtime)"
fi
# The first muse revision closed with `)),` (one `)` too many), which is not
# valid TypeScript. Repair a checkout it already damaged; a no-op otherwise.
if [ -f "$onecli_ts" ] && grep -q "withMuseDelegateRuntime" "$onecli_ts"; then
  python3 - "$onecli_ts" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
broken = "onecliUrl ? agyExecutorAssigned(onecliUrl, onecliApiKey, input.key.agentGroupId) : null)), async () =>\n      onecliUrl ? museExecutorAssigned(onecliUrl, onecliApiKey, input.key.agentGroupId) : false);"
fixed = "onecliUrl ? agyExecutorAssigned(onecliUrl, onecliApiKey, input.key.agentGroupId) : null), async () =>\n      onecliUrl ? museExecutorAssigned(onecliUrl, onecliApiKey, input.key.agentGroupId) : false);"
if broken in s:
    open(p, "w").write(s.replace(broken, fixed, 1))
    print(f"repaired {p} (Muse delegate unbalanced close)")
PY
fi
if [ -f "$onecli_ts" ] && ! grep -q "withMuseDelegateRuntime" "$onecli_ts"; then
  python3 - "$onecli_ts" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
needle = "import { agyExecutorAssigned, withAgyDelegateRuntime } from './argus-agy-stub.js';"
assert needle in s, "run install after the Antigravity delegate hook is present"
s = s.replace(needle, needle + "\nimport { museExecutorAssigned, withMuseDelegateRuntime } from './argus-muse-stub.js';", 1)
head = "  const config = await withAgyDelegateRuntime(await withOpencodeDelegateRuntime("
tail = "onecliUrl ? agyExecutorAssigned(onecliUrl, onecliApiKey, input.key.agentGroupId) : null);"
assert head in s and tail in s, "onecli.ts ensureSession shape changed upstream"
s = s.replace(head, "  const config = await withMuseDelegateRuntime(await withAgyDelegateRuntime(await withOpencodeDelegateRuntime(", 1)
s = s.replace(tail, tail[:-2] + "), async () =>\n      onecliUrl ? museExecutorAssigned(onecliUrl, onecliApiKey, input.key.agentGroupId) : false);", 1)
open(p, "w").write(s)
PY
  echo "patched $onecli_ts (Muse delegate sentinel runtime)"
fi
onecli_test="$target/src/gateway-providers/onecli.test.ts"
if [ -f "$onecli_test" ] && grep -q 'expect(fetchMock).toHaveBeenCalledTimes(1);' "$onecli_test"; then
  python3 - "$onecli_test" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
old = "    expect(fetchMock).toHaveBeenCalledTimes(1);"
new = """    const healthFetches = fetchMock.mock.calls.filter(([url]) =>
      String(url).endsWith('/v1/health'),
    );
    expect(healthFetches).toHaveLength(1);"""
assert old in s, "onecli health-monitor test shape changed upstream"
open(p, "w").write(s.replace(old, new, 1))
PY
  echo "patched $onecli_test (health monitor counts /v1/health only)"
fi
if [ -f "$onecli_ts" ] && ! grep -q "argus-onecli-git-ca" "$onecli_ts"; then
  python3 - "$onecli_ts" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
needle = "import { cursorExecutorAssigned, withCursorDelegateRuntime } from './argus-cursor-stub.js';"
assert needle in s, "run install after the cursor delegate hook is present"
s = s.replace(
    needle,
    needle + "\nimport { applyGitSslCaInfo } from './argus-onecli-git-ca.js';",
    1,
)
old = "  for (const stub of config.credentialStubs ?? []) mount('stub', stub.content, stub.containerPath);\n  return { env, mounts };"
new = """  for (const stub of config.credentialStubs ?? []) mount('stub', stub.content, stub.containerPath);
  applyGitSslCaInfo(env, config.caCertificateContainerPath);
  return { env, mounts };"""
assert old in s, "onecli.ts contributionFromConfig shape changed upstream"
open(p, "w").write(s.replace(old, new, 1))
PY
  echo "patched $onecli_ts (GIT_SSL_CAINFO for git smart HTTP)"
fi
if [ -f "$onecli_test" ]; then
  patch_result="$(
    python3 - "$onecli_test" <<'PY'
import sys
p = sys.argv[1]
original = open(p).read()
s = original
canonical = """    const contributionEnv = lease.contribution?.env;
    if (!contributionEnv) throw new Error('missing contribution env');
    // GIT_SSL_CAINFO tracks the combined CA bundle when the host trust store is available.
    expect(contributionEnv.GIT_SSL_CAINFO).toBe(
      contributionEnv.SSL_CERT_FILE ?? '/tmp/onecli-ca.pem',
    );"""
legacy = """    // GIT_SSL_CAINFO tracks the combined CA bundle when the host trust store is available.
    expect(lease.contribution.env.GIT_SSL_CAINFO).toBe(
      lease.contribution.env.SSL_CERT_FILE ?? '/tmp/onecli-ca.pem',
    );"""
for bad in (
    "        GIT_SSL_CAINFO: '/tmp/onecli-ca.pem',\n",
    "        GIT_SSL_CAINFO: '/tmp/onecli-combined-ca.pem',\n",
):
    s = s.replace(bad, "")
if legacy in s:
    s = s.replace(legacy, canonical)
elif canonical not in s:
    anchor = """    });
    expect(withProviderEnv({}, '')).toEqual({});"""
    insert = f"""    }});
{canonical}
    expect(withProviderEnv({{}}, '')).toEqual({{}});"""
    assert anchor in s, "onecli session contribution test shape changed upstream"
    s = s.replace(anchor, insert, 1)
if s != original:
    open(p, "w").write(s)
    print("patched")
PY
  )"
  if [ "$patch_result" = patched ]; then
    echo "patched $onecli_test (expects GIT_SSL_CAINFO on gateway contribution)"
  fi
fi
# Upstream's onecli.test.ts never opens NanoClaw's database, but the local-harness
# hook patched into ensureSession above looks the agent group up there, so the
# lookup threw "Database not initialized". The test now stubs only getAgentGroup
# to find no group, which takes the hook's no-group path (config unchanged); the
# group-found path is covered by argus-local-harness.test.ts. The mock goes right
# after the test's vitest import (vi.mock is hoisted; an import list split over
# lines matches too, checked in the script); no such import stops the install,
# like every other anchor here.
if [ -f "$onecli_test" ] && grep -q "withLocalHarnessRuntimeForGroup" "$onecli_ts" \
    && ! grep -q "vi.mock('../db/agent-groups.js'" "$onecli_test"; then
  patch_result="$(
    python3 - "$onecli_test" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
import re
mock = """
// Argus: the local-harness hook in ensureSession looks the agent group up in
// NanoClaw's database, which this test never opens; stub the lookup (install.sh).
// The rest of the module stays real: other modules in the graph import it.
vi.mock('../db/agent-groups.js', async (original) => ({
  ...(await original<typeof import('../db/agent-groups.js')>()),
  getAgentGroup: async () => undefined,
}));
"""
# [^;] also matches newlines, so an import list split over lines still matches.
vitest_import = re.compile(r"^import [^;]*\bfrom ['\"]vitest['\"];?[ \t]*\n", re.M)
assert vitest_import.search("import {\n  describe,\n  it,\n} from 'vitest';\n")
first = vitest_import.search(s)
assert first, "onecli test has no vitest import to anchor the mock on"
at = first.end()
open(p, "w").write(s[:at] + mock + s[at:])
print("patched")
PY
  )"
  if [ "$patch_result" = patched ]; then
    echo "patched $onecli_test (agent group lookup for the local-harness hook)"
  fi
fi

codex_ts="$target/container/agent-runner/src/providers/codex-app-server.ts"
if [ -f "$codex_ts" ]; then
  patch_result="$(
    python3 - "$codex_ts" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
original = s
if "GIT_HTTP_PROXY_AUTHMETHOD" not in s:
    old = "  'GIT_SSL_CAINFO',\n  'HOME',"
    new = "  'GIT_SSL_CAINFO',\n  'GIT_HTTP_PROXY_AUTHMETHOD',\n  'GIT_TERMINAL_PROMPT',\n  'HOME',"
    assert old in s, "codex-app-server CODEX_ENV_ALLOWLIST shape changed upstream"
    s = s.replace(old, new, 1)
runtime_keys = [
    "CURSOR_CONFIG_DIR",
    "GEMINI_API_KEY",
    "ARGUS_AGY_OAUTH_STUB",
    "XDG_CONFIG_HOME",
    "ARGUS_REPOSITORIES_JSON",
    "ARGUS_GIT_AUTHOR_NAME",
    "ARGUS_GIT_AUTHOR_EMAIL",
    "ARGUS_CODEX_TURN_TIMEOUT_MS",
    "ARGUS_COMMAND_GUARD",
    "ARGUS_MERGE_AUTH_KEY",
    "ARGUS_MERGE_AUTH_TASK",
    "ARGUS_MERGE_AUTH_ATTEMPT",
    "ARGUS_MERGE_AUTHORIZED",
    "ARGUS_MERGE_APPROVED_PR",
    "ARGUS_MERGE_APPROVED_SHA",
    "ARGUS_MERGE_DENIED",
]
missing = [k for k in runtime_keys if f"  '{k}',\n" not in s]
if missing:
    insert = "".join(f"  '{k}',\n" for k in missing)
    anchor = "  'CODEX_HOME',\n"
    assert anchor in s, "codex-app-server CODEX_ENV_ALLOWLIST missing CODEX_HOME anchor"
    s = s.replace(anchor, insert + anchor, 1)
if s != original:
    open(p, "w").write(s)
    print("patched")
PY
  )"
  if [ "$patch_result" = patched ]; then
    echo "patched $codex_ts (Codex env allowlist: git, Cursor delegate, Gitea map, command guard, merge authorization)"
  fi
fi

container_runner="$target/src/container-runner.ts"
if [ -f "$container_runner" ] && ! grep -q "argusRepositoriesJson" "$container_runner"; then
  python3 - "$container_runner" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
old = """  const contributedEnv: Record<string, string> = {
    ...(contribution.env ?? {}),
    ...(gateway.env ?? {}),
  };"""
new = """  const contributedEnv: Record<string, string> = {
    ...(contribution.env ?? {}),
    ...(gateway.env ?? {}),
  };
  const argusRepositoriesJson = process.env.ARGUS_REPOSITORIES_JSON?.trim();
  if (argusRepositoriesJson) {
    contributedEnv.ARGUS_REPOSITORIES_JSON = argusRepositoriesJson;
  }"""
assert old in s, "container-runner composeSessionSpec contributedEnv block changed upstream"
open(p, "w").write(s.replace(old, new, 1))
PY
  echo "patched $container_runner (host ARGUS_REPOSITORIES_JSON → agent contributedEnv)"
fi
if [ -f "$container_runner" ] && ! grep -q "ARGUS_GIT_AUTHOR_NAME" "$container_runner"; then
  python3 - "$container_runner" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
old = """  const contributedEnv: Record<string, string> = {
    ...(contribution.env ?? {}),
    ...(gateway.env ?? {}),
  };"""
new = old + """
  for (const key of ['ARGUS_GIT_AUTHOR_NAME', 'ARGUS_GIT_AUTHOR_EMAIL', 'ARGUS_COMMAND_GUARD']) {
    const value = process.env[key];
    if (value?.trim()) contributedEnv[key] = value;
  }"""
assert old in s, "container-runner composeSessionSpec contributedEnv block changed upstream"
open(p, "w").write(s.replace(old, new, 1))
PY
  echo "patched $container_runner (host git identity → agent contributedEnv)"
fi
# The trusted forge-review policy (settings 3.12) rides the same list; extend a runner
# patched before it existed.
if [ -f "$container_runner" ] && ! grep -q "ARGUS_FORGE_REVIEW" "$container_runner"; then
  python3 - "$container_runner" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
old = "'ARGUS_COMMAND_GUARD']"
assert old in s, "container-runner forwarded-env list changed upstream"
open(p, "w").write(s.replace(old, "'ARGUS_COMMAND_GUARD', 'ARGUS_FORGE_REVIEW']", 1))
PY
  echo "patched $container_runner (host ARGUS_FORGE_REVIEW → agent contributedEnv)"
fi
# The trusted hold-the-PR flag (settings 3.14, `review.before_pr`) rides the same list.
if [ -f "$container_runner" ] && ! grep -q "ARGUS_REVIEW_BEFORE_PR" "$container_runner"; then
  python3 - "$container_runner" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
old = "'ARGUS_FORGE_REVIEW'"
assert old in s, "container-runner forwarded-env list changed upstream"
open(p, "w").write(s.replace(old, "'ARGUS_FORGE_REVIEW', 'ARGUS_REVIEW_BEFORE_PR'", 1))
PY
  echo "patched $container_runner (host ARGUS_REVIEW_BEFORE_PR → agent contributedEnv)"
fi
# The per-attempt merge authorization (github-repositories spec 3.4) rides the same list; its
# own idempotent script also extends a runner that already carries ARGUS_FORGE_REVIEW and drops
# a stale tuple from a prepopulated contribution or gateway env.
if [ -f "$container_runner" ]; then
  python3 "$here/patch-merge-auth-env.py" "$target"
fi

codex_test="$target/container/agent-runner/src/providers/codex-app-server.test.ts"
if [ -f "$codex_test" ]; then
  patch_result="$(
    python3 - "$codex_test" <<'PY'
import sys
p = sys.argv[1]
original = open(p).read()
s = original
marker = "GIT_HTTP_PROXY_AUTHMETHOD for OneCLI git smart HTTP"
if marker not in s:
    s = s.replace(
        """      HTTPS_PROXY: 'http://proxy',
      OPENAI_API_KEY: 'sk-test',""",
        """      HTTPS_PROXY: 'http://proxy',
      GIT_SSL_CAINFO: '/tmp/onecli-ca.pem',
      GIT_HTTP_PROXY_AUTHMETHOD: 'basic',
      GIT_TERMINAL_PROMPT: '0',
      ARGUS_GIT_AUTHOR_NAME: 'Argus Test',
      ARGUS_GIT_AUTHOR_EMAIL: 'test@example.invalid',
      OPENAI_API_KEY: 'sk-test',""",
        1,
    )
    s = s.replace(
        """    expect(env.HTTPS_PROXY).toBe('http://proxy');
    expect(env.OPENAI_API_KEY).toBeUndefined();""",
        """    expect(env.HTTPS_PROXY).toBe('http://proxy');
    // GIT_HTTP_PROXY_AUTHMETHOD for OneCLI git smart HTTP through the SDK proxy tunnel.
    expect(env.GIT_SSL_CAINFO).toBe('/tmp/onecli-ca.pem');
    expect(env.GIT_HTTP_PROXY_AUTHMETHOD).toBe('basic');
    expect(env.GIT_TERMINAL_PROMPT).toBe('0');
    expect(env.ARGUS_GIT_AUTHOR_NAME).toBe('Argus Test');
    expect(env.ARGUS_GIT_AUTHOR_EMAIL).toBe('test@example.invalid');
    expect(env.OPENAI_API_KEY).toBeUndefined();""",
        1,
    )
    assert marker in s, "codex-app-server env test shape changed upstream"
runtime_marker = "forwards Cursor delegate and Gitea allowlist env"
if runtime_marker not in s and "expect(env.CURSOR_CONFIG_DIR)" not in s:
    assert "      GIT_TERMINAL_PROMPT: '0'," in s, "codex-app-server env test input changed upstream"
    assert "    expect(env.GIT_TERMINAL_PROMPT).toBe('0');" in s, "codex-app-server env test assertion changed upstream"
    s = s.replace(
        "      GIT_TERMINAL_PROMPT: '0',",
        """      GIT_TERMINAL_PROMPT: '0',
      CURSOR_CONFIG_DIR: '/home/node/.config/cursor',
      XDG_CONFIG_HOME: '/home/node/.config',
      ARGUS_REPOSITORIES_JSON: '{"radar":"https://git.example.test/radar/radar.git"}',
""",
        1,
    )
    s = s.replace(
        "    expect(env.GIT_TERMINAL_PROMPT).toBe('0');",
        """    expect(env.GIT_TERMINAL_PROMPT).toBe('0');
    // forwards Cursor delegate and Gitea allowlist env
    expect(env.CURSOR_CONFIG_DIR).toBe('/home/node/.config/cursor');
    expect(env.XDG_CONFIG_HOME).toBe('/home/node/.config');
    expect(env.ARGUS_REPOSITORIES_JSON).toBe(
      '{"radar":"https://git.example.test/radar/radar.git"}',
    );
""",
        1,
    )
    assert "expect(env.CURSOR_CONFIG_DIR)" in s, "codex-app-server env test runtime keys missing"
if s != original:
    open(p, "w").write(s)
    print("patched")
PY
  )"
  if [ "$patch_result" = patched ]; then
    echo "patched $codex_test (Codex env forwards git, Cursor delegate, Gitea map)"
  fi
fi

providers_dir="$target/container/agent-runner/src/providers"
mkdir -p "$providers_dir"
cp "$here/overlays/codex-turn-timeout.ts" "$here/overlays/codex-turn-timeout.test.ts" "$providers_dir/"
# Claude Code's quota block ("You've hit your session limit · resets 2am (UTC)") reaches the
# channel as a structured providerFailure, never as upstream text.
cp "$here/overlays/claude-rate-limit.ts" "$here/overlays/claude-rate-limit.test.ts" \
  "$here/overlays/claude.rate-limit.test.ts" "$providers_dir/"
# Codex's usage limit ("You've hit your usage limit … try again at …") likewise.
cp "$here/overlays/codex-usage-limit.ts" "$here/overlays/codex-usage-limit.test.ts" "$providers_dir/"
python3 "$here/patch-claude-rate-limit.py" "$target"
# A task run's unwrapped final reply (a bare `COMPLETE:`) must reach the send_message nudge, not
# the chat wrap-nudge: the task-run result door drops both plain text and <message> blocks.
python3 "$here/patch-task-unwrapped-nudge.py" "$target"
# The harness's own token usage (claude.ts, codex.ts) for the host to post (account usage spec 3.10).
cp "$here/overlays/harness-usage.ts" "$here/overlays/harness-usage.test.ts" "$providers_dir/"
python3 "$here/patch-harness-usage.py" "$target"
# The Codex app-server child PATH wiring lives in install-engines.sh: its target
# (the upstream Codex payload's codex-app-server.ts) only exists once the engines
# overlay has copied the payload, which runs after this script.

codex_provider="$providers_dir/codex.ts"
if [ -f "$codex_provider" ]; then
  patch_result="$(
    python3 - "$codex_provider" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
original = s
marker = "from './codex-turn-timeout.js'"
if marker not in s:
    anchor = "} from './codex-app-server.js';"
    assert anchor in s, "codex.ts import block changed upstream"
    s = s.replace(
        anchor,
        "} from './codex-app-server.js';\nimport { resolveCodexTurnTimeoutMs } from './codex-turn-timeout.js';",
        1,
    )
s = s.replace("const TURN_TIMEOUT_MS = 10 * 60 * 1000;\n", "")
turn_anchor = "  let turnId: string | null = null;\n"
turn_insert = (
    "  let turnId: string | null = null;\n\n"
    "  const turnTimeoutMs = resolveCodexTurnTimeoutMs();\n"
)
if "const turnTimeoutMs = resolveCodexTurnTimeoutMs();" not in s:
    assert turn_anchor in s, "runOneTurn turnId declaration changed upstream"
    s = s.replace(turn_anchor, turn_insert, 1)
old_timer = """  const timer = setTimeout(() => {
    state.error = new Error(`Turn timed out after ${TURN_TIMEOUT_MS}ms`);
    finishTurn();
    kick();
  }, TURN_TIMEOUT_MS);"""
new_timer = """  const timer = setTimeout(() => {
    if (!turnDone && turnId) {
      void interruptCodexTurn(server, threadId, turnId).catch(() => {});
    }
    state.error = new Error(`Turn timed out after ${turnTimeoutMs}ms`);
    finishTurn();
    kick();
  }, turnTimeoutMs);"""
if old_timer in s:
    s = s.replace(old_timer, new_timer, 1)
elif "interruptCodexTurn(server, threadId, turnId)" not in s:
    partial = """  const timer = setTimeout(() => {
    state.error = new Error(`Turn timed out after ${turnTimeoutMs}ms`);
    finishTurn();
    kick();
  }, turnTimeoutMs);"""
    assert partial in s, "codex.ts turn timer block changed upstream"
    s = s.replace(
        partial,
        new_timer,
        1,
    )
if s != original:
    open(p, "w").write(s)
    print("patched")
PY
  )"
  if [ "$patch_result" = patched ]; then
    echo "patched $codex_provider (configurable Codex turn timeout + interrupt on expiry)"
  fi
fi

# Codex sandbox profile, opt-in per worker (docs/specs/codex-sandbox-profile.spec.md).
# Files only: nothing here loads AppArmor, needs root, or turns the profile on. The
# seccomp JSON lands at <checkout>/security/, the one fixed path the driver reads.
cp "$here/argus-codex-sandbox.ts" "$target/src/drivers/argus-codex-sandbox.ts"
cp "$here/argus-codex-sandbox.test.ts" "$target/src/drivers/argus-codex-sandbox.test.ts"
cp "$here/argus-codex-sandbox-composition.test.ts" "$target/src/argus-codex-sandbox-composition.test.ts"
mkdir -p "$target/security"
cp "$tools/security/argus-codex-worker.seccomp.json" "$target/security/argus-codex-worker.seccomp.json"

# Idempotent and upgrading: also rewrites an earlier version of these hooks (patch-codex-sandbox.py).
python3 "$here/patch-codex-sandbox.py" "$target"

# Bounded docker rm/ps removal confirmation (session teardown race).
cp "$here/overlays/docker-stop-removal.ts" "$here/overlays/docker-stop-removal.test.ts" \
  "$here/overlays/docker-driver-teardown.test.ts" "$target/src/drivers/"
python3 "$here/patch-docker-teardown.py" "$target"

# Spec admission: admit the exact Copilot gateway sentinel in the contributed env lane only.
python3 "$here/patch-gateway-sentinel.py" "$target"
cp "$here/argus-gateway-sentinel-composition.test.ts" "$target/src/argus-gateway-sentinel-composition.test.ts"

# Pre-create session bind-mount stubs as the host uid (workspace-cleanup.spec.md 3.3).
cp "$here/overlays/session-mount-stubs.ts" "$here/overlays/session-mount-stubs.test.ts" \
  "$target/src/"
python3 "$here/patch-session-mount-stubs.py" "$target"

# The repository preflight session takes its gateway lease through the worker path's admission gate.
python3 "$here/patch-gateway-session-export.py" "$target"
# Claims and preflight sessions wait for startup adoption, which stops any session without a database row.
python3 "$here/patch-startup-adoption-gate.py" "$target"

# No blanket running-session ceiling (reconcile-session.ts): only a stale message claim kills.
python3 "$here/patch-no-session-ceiling.py" "$target"

# Raise-only OOM priority and CPU-count shims for harness command shells (agent-resource-hygiene.spec.md).
# The shim files ship in the agent image (engines/Dockerfile.tools-layer); this wires session containers to them.
python3 "$here/patch-agent-resource-hygiene.py" "$target"
python3 "$here/patch-git-worker-attribution.py" "$target"

# Harness system prompt: no Co-Authored-By / attribution trailers in commit messages (worker-lifecycle spec 3.8).
python3 "$here/patch-commit-trailers.py" "$target"

# No self-modifying tools for Argus agents (internal orchestrator spec 3.1): create_agent,
# install_packages and add_mcp_server need a NanoClaw owner's approval, which no Argus host has.
mcp_tools="$target/container/agent-runner/src/mcp-tools/index.ts"
if ! grep -q "argus: no self-modifying tools" "$mcp_tools"; then
  python3 - "$mcp_tools" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
old = "import './agents.js';\nimport './self-mod.js';\n"
assert old in s, "mcp-tools/index.ts imports changed upstream"
open(p, "w").write(s.replace(old, "// argus: no self-modifying tools (agents.js, self-mod.js are not loaded).\n", 1))
PY
  echo "patched $mcp_tools (no self-modifying tools)"
fi

echo "installed. Next: (cd $target && pnpm run build && pnpm exec vitest run src/channels/argus.test.ts)"
