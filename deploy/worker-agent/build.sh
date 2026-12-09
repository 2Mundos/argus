#!/usr/bin/env bash
# Build the standalone worker agent image (deploy/worker-agent/Dockerfile):
#   deploy/worker-agent/build.sh [TAG] [extra docker build args]     TAG defaults to argus-worker-agent:latest
# Stages a flat build context from packages/worker-tools/ and the reused install scripts under
# integrations/nanoclaw/ (nothing is copied into the repo), then runs docker build. No NanoClaw
# checkout is involved. Pins come from integrations/nanoclaw/engines/engine-pins.sh.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$here/../.."
tools="$root/packages/worker-tools"
nc="$root/integrations/nanoclaw"
eng="$nc/engines"
tag="${1:-argus-worker-agent:latest}"
shift || true
# shellcheck source=../../integrations/nanoclaw/engines/engine-pins.sh
. "$eng/engine-pins.sh"
ctx="$(mktemp -d)"
trap 'rm -rf "$ctx"' EXIT
cp -p "$tools"/engines/*.mjs "$tools"/engines/*.json "$tools"/engines/{command_guard,commit_attribution,repeat_guard}.py \
  "$tools/engines/argus-git" "$tools/gitea-api.mjs" "$tools/github-api.mjs" "$tools/argus-task.mjs" \
  "$tools/security/argus-codex-worker.apparmor" "$tools/security/argus-codex-worker.seccomp.json" "$ctx/"
mkdir -p "$ctx/git-hooks"
cp -p "$tools/engines/git-hooks/commit-msg" "$ctx/git-hooks/"
cp -p "$eng"/{probe-managed-settings,install-kubectl,install-cursor-agent,install-agy,install-muse,argus-worker-login-path}.sh \
  "$nc/install-dsh.sh" "$nc"/argus-oom-priority.sh "$nc"/argus-cpu-count.sh "$nc"/argus-cpu-count.cjs \
  "$nc"/argus-cpu-count-sitecustomize.py "$ctx/"
docker build -f "$here/Dockerfile" \
  --build-arg "CLAUDE_CODE_VERSION=$CLAUDE_CODE_VERSION" --build-arg "CODEX_VERSION=$CODEX_VERSION" \
  --build-arg "OPENCODE_VERSION=$OPENCODE_VERSION" -t "$tag" "$@" "$ctx"
