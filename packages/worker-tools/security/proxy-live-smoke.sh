#!/usr/bin/env bash
# Opt-in live smoke of one engine through the credential proxy (credential-proxy.spec.md 4).
#
# Run INSIDE a worker container that Argus started with a proxy lease (its HTTPS_PROXY,
# trust bundle and lease token are already in the environment). Costs one real model call
# on the cheapest model; nothing here holds or prints a secret. Refuses to run unless
# ARGUS_LIVE_SMOKE=1.
#
#   ARGUS_LIVE_SMOKE=1 [SMOKE_MODEL=M] proxy-live-smoke.sh claude|codex|opencode|cursor|agy|muse|git REPO_URL
#
# SMOKE_MODEL picks the model (use the engine's cheapest); unset, the engine's default.
# Prints PASS/FAIL per step. The hosts and paths the CLI reached are in the API log
# (`credential proxy` lines: lease, mode, upstream_host, status); compare them with the
# per-engine tables in the spec. Runbook: CREDENTIAL-PROXY-RUNBOOK.md.
set -euo pipefail

[ "${ARGUS_LIVE_SMOKE:-}" = 1 ] || { echo "set ARGUS_LIVE_SMOKE=1 to spend a real model call" >&2; exit 2; }
engine="${1:-}"
[ -n "$engine" ] || { echo "usage: $0 ENGINE [REPO_URL]" >&2; exit 2; }

fail=0
check() { # check NAME CONDITION...
  local name="$1"; shift
  if "$@"; then echo "PASS $name"; else echo "FAIL $name"; fail=1; fi
}

check "proxy wired (HTTPS_PROXY set)" test -n "${HTTPS_PROXY:-}"
check "trust bundle present" test -s "${SSL_CERT_FILE:-/nonexistent}"
check "NODE_USE_ENV_PROXY=1 (Node fetch ignores HTTPS_PROXY otherwise)" test "${NODE_USE_ENV_PROXY:-}" = 1

out="$(mktemp)"
trap 'rm -f "$out"' EXIT
prompt="Reply with the single word OK."
case "$engine" in
  claude) cmd=(claude -p "$prompt" --model "${SMOKE_MODEL:-haiku}") ;;
  codex) cmd=(codex exec --skip-git-repo-check ${SMOKE_MODEL:+-m "$SMOKE_MODEL"} "$prompt") ;;
  opencode) cmd=(opencode run ${SMOKE_MODEL:+-m "$SMOKE_MODEL"} "$prompt") ;;
  cursor) cmd=(agent -p ${SMOKE_MODEL:+--model "$SMOKE_MODEL"} "$prompt") ;;
  agy) cmd=(agy -p "$prompt") ;;
  muse) printf '%s\n' "$prompt" >"$out.prompt"; cmd=(muse exec ${SMOKE_MODEL:+--model "$SMOKE_MODEL"} --prompt-file "$out.prompt") ;;
  git) cmd=(git ls-remote "${2:?REPO_URL}") ;;
  *) echo "unknown engine $engine" >&2; exit 2 ;;
esac

if timeout 300 "${cmd[@]}" </dev/null >"$out" 2>&1; then rc=0; else rc=$?; fi
check "$engine exited 0" test "$rc" = 0
if [ "$engine" = git ]; then
  check "refs listed" grep -q 'refs/heads/' "$out"
else
  check "model answered" grep -qi 'ok' "$out"
fi
tail -n 20 "$out"
rm -f "$out.prompt"
exit "$fail"
