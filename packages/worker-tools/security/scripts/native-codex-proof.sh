#!/usr/bin/env bash
# Proof of the native Codex wiring (docs/specs/native-worker.spec.md 3.9). COMMITTED, NOT RUN
# by the worker that wrote it (that session has no Docker socket). The orchestrator runs it on a
# host that has the AppArmor profile loaded, after the launcher change is merged and
# `argus worker setup --native` (or `argus update`) regenerated worker.env.
#
#   native-codex-proof.sh            print the flags and expected labels only (default, safe)
#   native-codex-proof.sh --run      also run the disposable probe container
#
# Env: ARGUS_HOME (default ~/.argus), ARGUS_AGENT_IMAGE (default: read from worker.env).
set -euo pipefail

home=${ARGUS_HOME:-$HOME/.argus}
wenv=$home/worker.env
[ -r "$wenv" ] || { echo "no $wenv; run \`argus worker setup --native\`" >&2; exit 2; }
get() { sed -n "s/^$1='\(.*\)'\$/\1/p" "$wenv"; }
bwrap=$(get ARGUS_WORKER_CODEX_BWRAP)
seccomp=$(get ARGUS_WORKER_SECCOMP)
image=${ARGUS_AGENT_IMAGE:-$(get ARGUS_AGENT_IMAGE)}
[ "$bwrap" = 1 ] && [ -f "$seccomp" ] || {
	echo "worker.env does not enable Codex (CODEX_BWRAP='$bwrap', SECCOMP='$seccomp'); see \`argus worker status\`" >&2
	exit 3
}

# Flags the worker adds for a Codex session (apps/worker runner.build_run_args), in order.
flags=(
	--init --read-only --cap-drop ALL
	--security-opt no-new-privileges
	--security-opt "seccomp=$seccomp"
	--security-opt apparmor=argus-codex-worker
	--env ARGUS_CODEX_SANDBOX=bwrap
)
echo "docker run ${flags[*]} $image"
cat <<'LABELS'
expected enforcement (from /proc/self/attr/current and /proc/self/status inside the container):
  /proc/self/attr/current  argus-codex-worker (enforce)
  NoNewPrivs:              1
  Seccomp:                 2
  CapEff:                  0000000000000000
  unshare -U true          exits 0
LABELS

[ "${1:-}" = --run ] || exit 0
out=$(docker run --rm --network none --pull=never "${flags[@]}" --entrypoint sh "$image" -c \
	'cat /proc/self/attr/current; grep -E "^(NoNewPrivs|Seccomp|CapEff):" /proc/self/status; unshare -U true && echo unshare-ok')
echo "$out"
for want in 'argus-codex-worker (enforce)' 'NoNewPrivs:[[:space:]]*1' 'Seccomp:[[:space:]]*2' 'CapEff:[[:space:]]*0+$' 'unshare-ok'; do
	grep -Eq "$want" <<<"$out" || { echo "MISSING: $want" >&2; exit 1; }
done
echo "ALL-AS-EXPECTED"
