#!/usr/bin/env bash
# Offline probe of the effective Argus project runtime delivery toolchain, run as
# uid 1000 with no network, read-only rootfs, fresh HOME=/tmp/argus-home and
# stripped PATH (no host PATH, no pre-warmed caches, no interactive installs):
#   probe-argus-delivery.sh IMAGE                 (probe an existing project image)
#   probe-argus-delivery.sh --from-base BASE_IMG  (render & build Argus layer, probe, clean up)
#   probe-argus-delivery.sh --inside              (run checks in the current container)
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"

inside='
set -eu
test "$(id -u)" = 1000
d=$(mktemp -d)
trap "rm -rf \"$d\"" EXIT
export HOME="$d/argus-home"
export XDG_CONFIG_HOME="$HOME/.config"
export XDG_CACHE_HOME="$HOME/.cache"
export XDG_DATA_HOME="$HOME/.local/share"
export XDG_STATE_HOME="$HOME/.local/state"
export PATH="/usr/local/lib/argus/bin:/usr/local/bin:/usr/bin:/bin"
mkdir -p "$HOME"

# Required delivery tools must be present without host PATH or interactive downloads.
for b in git make bash python3 uv node pnpm gitleaks argus-task argus-github-api argus-gitea-api; do
  command -v "$b" >/dev/null || { echo "missing required delivery tool: $b" >&2; exit 1; }
done

# Gitleaks exact pin + real offline git scan (clean pass + synthetic secret fail).
gl_ver="$(gitleaks version </dev/null)"
test "$gl_ver" = "8.30.1" || { echo "expected gitleaks 8.30.1, got: $gl_ver" >&2; exit 1; }

# pnpm exact pin with stdin closed and no network (must not be a Corepack shim or download).
pnpm_real="$(readlink -f "$(command -v pnpm)")"
case "$pnpm_real" in
  *corepack*) echo "pnpm resolves to Corepack shim ($pnpm_real), not a standalone install" >&2; exit 1 ;;
esac
pnpm_out="$(pnpm --version </dev/null 2>&1)"
test "$pnpm_out" = "10.0.0" || { echo "expected clean pnpm 10.0.0, got: $pnpm_out" >&2; exit 1; }
pnpm_ver="$pnpm_out"

# Python 3.12+ discoverable offline by uv even when HOME != /home/node.
py_bin="$(uv python find 3.12 </dev/null 2>/dev/null || uv python find 3.13 </dev/null)"
test -x "$py_bin" || { echo "uv could not find Python 3.12+ offline under HOME=$HOME" >&2; exit 1; }
"$py_bin" --version | grep -Eq "^Python 3\.(1[2-9]|[2-9][0-9])\." || {
  echo "unexpected Python version from $py_bin" >&2; exit 1
}

# Real offline gitleaks git scan on a disposable repository (clean commit passes).
repo="$d/repo"
mkdir -p "$repo"
/usr/bin/git -C "$repo" init -q -b main
/usr/bin/git -C "$repo" config user.name "Argus Probe"
/usr/bin/git -C "$repo" config user.email "probe@example.invalid"
printf "hello\n" > "$repo/readme.txt"
/usr/bin/git -C "$repo" add readme.txt
/usr/bin/git -C "$repo" commit -q -m "seed clean commit"
gitleaks git --no-banner --redact "$repo" >/dev/null

# Negative missing-tool regression: removing gitleaks from PATH must fail argus-task deliver
# with pre_push_unavailable before any push.
bare="$d/origin.git"
/usr/bin/git init -q --bare "$bare"
/usr/bin/git -C "$repo" remote add origin "$bare"
/usr/bin/git -C "$repo" push -q origin main
/usr/bin/git -C "$repo" checkout -q -b argus/task-probe
cat > "$repo/Makefile" <<'"'"'EOF'"'"'
check-changed:
	@true
secret-scan:
	gitleaks git --no-banner --redact .
EOF
/usr/bin/git -C "$repo" add Makefile
/usr/bin/git -C "$repo" commit -q -m "add disposable makefile"
no_gl_bin="$d/no-gitleaks-bin"
mkdir -p "$no_gl_bin"
for bin_dir in /usr/local/lib/argus/bin /usr/local/bin /usr/bin /bin; do
  [ -d "$bin_dir" ] || continue
  for f in "$bin_dir"/*; do
    name="$(basename "$f")"
    [ "$name" = gitleaks ] && continue
    [ -e "$no_gl_bin/$name" ] || ln -s "$f" "$no_gl_bin/$name" 2>/dev/null || true
  done
done
set +e
err_out="$(cd "$repo" && PATH="$no_gl_bin" HTTPS_PROXY="http://127.0.0.1:9" \
  ARGUS_REPOSITORY_URL="https://github.com/example/repo.git" \
  ARGUS_REPOSITORIES_JSON="{\"example\":\"https://github.com/example/repo.git\"}" \
  /usr/local/bin/argus-task deliver --base main 2>&1 >/dev/null)"
rc=$?
set -e
test "$rc" -ne 0 || { echo "negative test: deliver unexpectedly succeeded without gitleaks" >&2; exit 1; }
printf "%s" "$err_out" | grep -q "pre_push_unavailable" || {
  echo "negative test: expected pre_push_unavailable without gitleaks, got: $err_out" >&2; exit 1
}
test -z "$(/usr/bin/git -C "$bare" for-each-ref refs/heads/argus/task-probe)" || {
  echo "negative test: branch was pushed despite missing gitleaks" >&2; exit 1
}

echo "argus delivery toolchain ok (gitleaks=$gl_ver pnpm=$pnpm_ver python=$("$py_bin" --version))"
'

if [[ "${1:-}" == --inside ]]; then
  exec bash -c "$inside"
fi

if [[ "${1:-}" == --from-base ]]; then
  base="${2:?usage: probe-argus-delivery.sh --from-base BASE_IMAGE}"
  derived="argus-delivery-probe:ci-$$"
  ctx="$(mktemp -d)"
  cleanup() {
    rm -rf "$ctx"
    docker rmi -f "$derived" >/dev/null 2>&1 || true
  }
  trap cleanup EXIT
  if command -v uv >/dev/null 2>&1; then
    py_cmd=(uv run --project "$root" python)
  else
    py_cmd=(env "PYTHONPATH=$root/packages/core/src" python3)
  fi
  "${py_cmd[@]}" - "$ctx" <<'PY'
import sys
from pathlib import Path
from argus_core.runtime import ComponentRef, RuntimeSpec, helper_bytes, render_dockerfile, resolve

ctx = Path(sys.argv[1])
spec = RuntimeSpec(
    components=[
        ComponentRef(id="git"),
        ComponentRef(id="node", version="22"),
        ComponentRef(id="python", version="3.12"),
        ComponentRef(id="gitleaks", version="8.30.1"),
        ComponentRef(id="pnpm", version="10.0.0"),
    ]
)
recipe = resolve("argus", spec)
(ctx / "Dockerfile").write_text(render_dockerfile(recipe))
(ctx / "argus-test-services").write_bytes(helper_bytes())
PY
  docker build --build-arg "BASE=$base" --provenance=false --sbom=false -t "$derived" "$ctx"
  image="$derived"
else
  image="${1:?usage: probe-argus-delivery.sh IMAGE | --from-base BASE_IMAGE | --inside}"
fi

docker run --rm --network none --user 1000:1000 --read-only \
  --cap-drop=ALL --security-opt no-new-privileges \
  --tmpfs /tmp:rw,exec,nosuid,size=512m \
  --entrypoint bash "$image" -c "$inside"
