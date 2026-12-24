#!/usr/bin/env bash
# Put the tools layer (Dockerfile.tools-layer) on an agent image:
#   apply-tools-layer.sh BASE TAG     BASE: image ref or id; TAG: the result
# TAG may equal BASE's tag: the layer is added on top of BASE as it is now, so
# running it twice stacks a harmless no-op layer. provision.sh calls it after
# tagging the fresh build, so a rebuild from scratch reproduces the result.
# The build context is a flat staging copy of this directory's layer files plus the
# Argus-owned tools from packages/worker-tools/ (engines/*, gitea-api.mjs, github-api.mjs,
# argus-task.mjs), so the image keeps the same files at the same paths.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
tools="$here/../../../packages/worker-tools"
base="${1:?usage: apply-tools-layer.sh BASE TAG}"
tag="${2:?usage: apply-tools-layer.sh BASE TAG}"
gitea_src="$tools/gitea-api.mjs"
[[ -f "$gitea_src" ]] || { echo "missing Gitea helper: $gitea_src" >&2; exit 2; }
[[ -f "$tools/github-api.mjs" ]] || { echo "missing GitHub helper: $tools/github-api.mjs" >&2; exit 2; }
ctx="$(mktemp -d)"
trap 'rm -rf "$ctx"' EXIT
shopt -s nullglob
cp -p "$tools"/engines/*.mjs "$tools"/engines/*.json "$tools/engines/command_guard.py" "$tools/engines/commit_attribution.py" "$tools/engines/repeat_guard.py" "$here/probe-managed-settings.sh" "$here/install-kubectl.sh" "$here/install-gitleaks.sh" "$here/install-uv.sh" "$ctx/"
cp -p "$tools/engines/argus-git" "$here/argus-worker-login-path.sh" "$ctx/"
mkdir -p "$ctx/git-hooks"
cp -p "$tools/engines/git-hooks/commit-msg" "$ctx/git-hooks/"
# Resource-hygiene shims (agent-resource-hygiene.spec.md) live one level up, next to their patch.
cp -p "$here"/argus-oom-priority.sh "$here"/argus-cpu-count.sh "$here"/argus-cpu-count.cjs \
  "$here"/argus-cpu-count-sitecustomize.py "$ctx/"
# Shared helper (also exercised by offline installer tests).
bash "$here/install-gitea-api.sh" stage-tools-ctx "$ctx"
docker build --build-arg "BASE=$base" -f "$here/Dockerfile.tools-layer" -t "$tag" "$ctx"
