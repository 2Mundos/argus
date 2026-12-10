#!/usr/bin/env bash
# Apply the engines overlay to a NanoClaw checkout (docs/specs/engines.spec.md):
#   deploy/worker-agent/engines/install-engines.sh /path/to/nanoclaw
# 1. the upstream Codex provider payload, unmodified, through the seams of the
#    checkout's own `add-codex` skill (copy list, barrels);
# 2. the pinned CLIs: claude, codex and opencode in container/cli-tools.json, the Cursor
#    agent through its checksummed install step;
# 3. argus-delegate in the agent image.
# Idempotent. It builds nothing and touches no running container.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
tools="$here/../../../packages/worker-tools"
nc="$here/../../../integrations/nanoclaw"
target="${1:?usage: install-engines.sh /path/to/nanoclaw}"
skill="$target/.claude/skills/add-codex/SKILL.md"
[ -f "$skill" ] || { echo "no add-codex skill in $target" >&2; exit 1; }

# The commit of upstream's `providers` branch the payload was reviewed at.
PROVIDERS_COMMIT="${PROVIDERS_COMMIT:-3959d1f055cba2320cf843b30834a278250346b8}"
# shellcheck source=engine-pins.sh
. "$here/engine-pins.sh"

git -C "$target" cat-file -e "$PROVIDERS_COMMIT^{commit}" 2>/dev/null \
  || git -C "$target" fetch --quiet origin "$PROVIDERS_COMMIT"

# 1. payload, as the skill's nc:copy directives declare
while read -r f; do
  mkdir -p "$target/$(dirname "$f")"
  git -C "$target" show "$PROVIDERS_COMMIT:$f" > "$target/$f"
done < <(awk '/^```nc:copy from-branch:providers/{f=1;next} /^```/{f=0} f&&NF' "$skill")
while read -r from _ to; do
  mkdir -p "$target/$(dirname "$to")"
  cp "$target/.claude/skills/add-codex/$from" "$target/$to"
done < <(awk '/^```nc:copy$/{f=1;next} /^```/{f=0} f&&/->/' "$skill")
# The Codex app-server child resolves the image-installed codex CLI (PNPM_HOME)
# via PATH (worker-lifecycle spec 3.8). This runs here, not install.sh: the
# patched file arrives with the payload copy above.
mkdir -p "$target/container/agent-runner/src/providers"
cp "$nc/overlays/codex-cli-path.ts" "$nc/overlays/codex-cli-path.test.ts" \
  "$target/container/agent-runner/src/providers/"
python3 "$nc/patch-codex-cli-path.py" "$target"
# The CLI authenticates from the gateway sentinel in CODEX_HOME; refuse by name when it is
# absent (codex-accounts spec).
cp "$nc/overlays/codex-credential.ts" "$nc/overlays/codex-credential.test.ts" \
  "$target/container/agent-runner/src/providers/"
python3 "$nc/patch-codex-credential.py" "$target"
# No hook-trust bypass: Codex's own trust, for the hooks the provider writes (the
# command guard and the memory hook), established before any thread (codex-hook-trust spec).
cp "$nc/overlays/codex-hook-trust.ts" "$nc/overlays/codex-hook-trust.test.ts" \
  "$target/container/agent-runner/src/providers/"
python3 "$nc/patch-codex-hook-trust.py" "$target"
for barrel in src/providers/index.ts src/provider-contracts/index.ts \
    container/agent-runner/src/provider-contracts/index.ts \
    container/agent-runner/src/providers/index.ts setup/providers/index.ts; do
  grep -q "import './codex.js';" "$target/$barrel" || printf "import './codex.js';\n" >> "$target/$barrel"
done
# The Muse harness over `muse acp` (muse accounts spec 3). Its test sits at container/
# because vitest runs that level and the provider imports nothing Bun-only.
cp "$nc/overlays/muse-provider.ts" "$target/container/agent-runner/src/providers/muse.ts"
cp "$nc/overlays/muse-provider.test.ts" "$target/container/argus-muse-provider.test.ts"
cp "$nc/overlays/muse-host.ts" "$target/src/providers/muse.ts"
for barrel in src/providers/index.ts container/agent-runner/src/providers/index.ts; do
  grep -q "import './muse.js';" "$target/$barrel" || printf "import './muse.js';\n" >> "$target/$barrel"
done
# The Google Antigravity harness over `agy acp` (google accounts spec 3).
cp "$nc/overlays/agy-provider.ts" "$target/container/agent-runner/src/providers/agy.ts"
cp "$nc/overlays/agy-provider.test.ts" "$target/container/argus-agy-provider.test.ts"
cp "$nc/overlays/agy-host.ts" "$target/src/providers/agy.ts"
for barrel in src/providers/index.ts container/agent-runner/src/providers/index.ts; do
  grep -q "import './agy.js';" "$target/$barrel" || printf "import './agy.js';\n" >> "$target/$barrel"
done

# 2. CLI manifest (exact versions from engine-pins.sh)
node - "$target/container/cli-tools.json" "$CLAUDE_CODE_VERSION" "$CODEX_VERSION" "$OPENCODE_VERSION" <<'JS'
const fs = require("fs");
const [file, claude, codex, opencode] = process.argv.slice(2);
const tools = JSON.parse(fs.readFileSync(file, "utf8"));
const want = [
  { name: "@anthropic-ai/claude-code", version: claude, onlyBuilt: true },
  { name: "@openai/codex", version: codex },
  { name: "opencode-ai", version: opencode, onlyBuilt: true },
];
for (const w of want) {
  const i = tools.findIndex((t) => t.name === w.name);
  if (i >= 0) tools[i] = w; else tools.push(w);
}
fs.writeFileSync(file, `${JSON.stringify(tools, null, 2)}\n`);
JS

# 3. image: the Cursor agent, Copilot CLI, Antigravity CLI, argus-delegate, the opt-in dsh install (ARGUS_DSH_ENABLED build arg), and a version smoke that fails the build
cp "$here/install-cursor-agent.sh" "$here/install-copilot-cli.sh" "$here/install-agy.sh" "$here/install-muse.sh" "$here/install-dsh.sh" "$tools/engines/argus-delegate.mjs" "$tools/engines/account-settings.mjs" "$tools/engines/opencode-gateway.mjs" "$tools/engines/anthropic-redirect.mjs" "$tools/engines/model-policy.mjs" "$tools/engines/model-policy.defaults.json" "$tools/engines/milestones.mjs" "$tools/engines/livelog.mjs" "$tools/engines/changes.mjs" "$tools/engines/usage.mjs" "$target/container/"
bash "$here/install-gitea-api.sh" stage-engines "$target"
python3 "$here/patch-engines-dockerfile.py" "$target/container/Dockerfile"
echo "engines overlay applied to $target"
