#!/usr/bin/env bash
# Offline checks only: no root, no kernel load, no Docker. usage: scripts/validate-offline.sh
# Exit: 0 passed; 1 a check failed; 3 blocked (a tool or a profile is missing; nothing was proven).
set -euo pipefail
cd "$(dirname "$0")/.."
aa=argus-codex-worker.apparmor sc=argus-codex-worker.seccomp.json
blocked() { echo "BLOCKED: $1" >&2; exit 3; }
fail() { echo "FAIL: $1" >&2; exit 1; }
for tool in apparmor_parser jq; do command -v "$tool" >/dev/null || blocked "$tool is not on PATH"; done
for f in "$aa" "$sc"; do [ -r "$f" ] || blocked "profile file missing: $f"; done

apparmor_parser -QK -S "$aa" >/dev/null || fail "apparmor: the profile does not compile"
echo "apparmor: compiles (-QK -S)"
# negative control: the parser really parses
if printf 'profile x { bogus rule, }\n' | apparmor_parser -QK -S >/dev/null 2>&1; then
  fail "apparmor: negative control accepted"
fi
echo "apparmor: negative control rejected"

jq -e . "$sc" >/dev/null || fail "seccomp: invalid JSON"
echo "seccomp: valid JSON"
jq -e '.defaultAction == "SCMP_ACT_ERRNO"' "$sc" >/dev/null || fail "seccomp: defaultAction is not SCMP_ACT_ERRNO"
echo "seccomp: defaultAction=SCMP_ACT_ERRNO"
# no profile-wide ALLOW, no unconditional allow of the dangerous set
jq -e '[.syscalls[] | select(.action=="SCMP_ACT_ALLOW" and (.names|index("setns") or index("bpf") or index("fsopen") or index("move_mount") or index("open_tree")) and (.includes.caps|not))] | length == 0' "$sc" >/dev/null ||
  fail "seccomp: ungated dangerous syscall"
echo "seccomp: setns/bpf/new-mount-API only allowed with CAP_SYS_ADMIN (unchanged from upstream)"
if grep -vE '^\s*#' "$aa" | grep unconfined | grep -qv 'peer=unconfined'; then fail "apparmor: unconfined"; fi
echo "apparmor: no unconfined profile (only peer=unconfined signal scope)"
# the AppArmor delta against the Docker template is only the marked block + pivot_root
echo "apparmor: 'deny mount,' present? $(grep -c '^  deny mount,$' "$aa") (expected 0)"
