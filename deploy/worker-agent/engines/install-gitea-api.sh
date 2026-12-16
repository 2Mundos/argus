#!/usr/bin/env bash
# Place argus-gitea-api and argus-github-api from packages/worker-tools/{gitea,github}-api.mjs.
# github-api.mjs imports ./gitea-api.mjs, so both modules always land side by side.
# Shared by apply-tools-layer.sh, deploy/worker-agent/build.sh, and offline tests.
#   install-gitea-api.sh stage-tools-ctx CTX         → CTX/{gitea,github}-api.mjs, argus-task.mjs
#   install-gitea-api.sh install-bin PREFIX          → PREFIX/usr/local/bin/{argus-gitea-api,argus-github-api,argus-task,gitea-api.mjs,github-api.mjs}
# argus-task (argus-task.mjs, task-helpers spec) imports both modules and ships with them
# through the tools layer and project layers (stage-tools-ctx).
# Idempotent. Does not need Docker, network, or secrets.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
tools="$here/../../../packages/worker-tools"
src="$tools/gitea-api.mjs"
gh_src="$tools/github-api.mjs"
task_src="$tools/argus-task.mjs"
for f in "$src" "$gh_src" "$task_src"; do [[ -f "$f" ]] || { echo "missing $f" >&2; exit 2; }; done

cmd="${1:?usage: install-gitea-api.sh stage-tools-ctx|install-bin DEST}"
dest="${2:?usage: install-gitea-api.sh $cmd DEST}"

case "$cmd" in
  stage-tools-ctx)
    mkdir -p "$dest"
    cp -p "$src" "$dest/gitea-api.mjs"
    cp -p "$gh_src" "$dest/github-api.mjs"
    cp -p "$task_src" "$dest/argus-task.mjs"
    ;;
  install-bin)
    # Same semantics as Dockerfile / install -m / COPY --chmod for the helper binary.
    bindir="$dest/usr/local/bin"
    mkdir -p "$bindir"
    install -m 0644 "$src" "$bindir/gitea-api.mjs"
    install -m 0755 "$src" "$bindir/argus-gitea-api"
    install -m 0644 "$gh_src" "$bindir/github-api.mjs"
    install -m 0755 "$gh_src" "$bindir/argus-github-api"
    install -m 0755 "$task_src" "$bindir/argus-task"
    ;;
  *)
    echo "unknown command: $cmd" >&2
    exit 2
    ;;
esac
