#!/usr/bin/env bash
# Proof of the native Codex wiring (docs/specs/native-worker.spec.md 3.9). Run it on a host that
# has the AppArmor profile loaded, after `argus worker setup` (or `argus update`) wrote
# worker-supervisor.env.
#
#   native-codex-proof.sh            print the flags and expected labels only (default, safe)
#   native-codex-proof.sh --run      also run the disposable probe container
#
# Env: ARGUS_HOME (default ${XDG_CONFIG_HOME:-~/.config}/argus, as the launcher),
#      ARGUS_AGENT_IMAGE (required: the "Agent image:" line of `argus worker status`).
# Exit: 0 as expected; 1 an expected enforcement is missing; 3 blocked (nothing was proven).
set -euo pipefail

blocked() { echo "BLOCKED: $1" >&2; exit 3; }
home=${ARGUS_HOME:-${XDG_CONFIG_HOME:-$HOME/.config}/argus}
wenv=$home/worker-supervisor.env
[ -r "$wenv" ] || blocked "no $wenv; run \`argus worker setup\`"
get() { sed -n "s/^$1='\(.*\)'\$/\1/p" "$wenv"; }
bwrap=$(get ARGUS_WORKER_CODEX_BWRAP)
seccomp=$(get ARGUS_WORKER_SECCOMP)
[ "$bwrap" = 1 ] && [ -f "$seccomp" ] ||
	blocked "$wenv does not enable Codex (CODEX_BWRAP='$bwrap', SECCOMP='$seccomp'); see \`argus worker status\`"
image=${ARGUS_AGENT_IMAGE:-}
[ -n "$image" ] || blocked "set ARGUS_AGENT_IMAGE to the \"Agent image:\" line of \`argus worker status\`"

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
command -v docker >/dev/null || blocked "docker is not on PATH"
docker image inspect "$image" >/dev/null 2>&1 ||
	blocked "image $image is not present, or the Docker daemon is unreachable"
rc=0
out=$(docker run --rm --network none --pull=never "${flags[@]}" --entrypoint sh "$image" -c \
	'cat /proc/self/attr/current; grep -E "^(NoNewPrivs|Seccomp|CapEff):" /proc/self/status; unshare -U true && echo unshare-ok') || rc=$?
echo "$out"
# 125-127: docker or the runtime never ran the probe (an unloaded AppArmor profile does this).
case $rc in
125 | 126 | 127) blocked "docker could not run the probe (exit $rc); is the AppArmor profile loaded? (RUNBOOK step 1)" ;;
esac
for want in 'argus-codex-worker \(enforce\)' 'NoNewPrivs:[[:space:]]*1' 'Seccomp:[[:space:]]*2' 'CapEff:[[:space:]]*0+$' 'unshare-ok'; do
	grep -Eq "$want" <<<"$out" || { echo "MISSING: $want" >&2; exit 1; }
done
echo "ALL-AS-EXPECTED"
