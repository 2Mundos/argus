#!/usr/bin/env bash
# Offline probe of the effective Argus project runtime delivery and Chromium
# toolchain, run as uid 1000 with no network, read-only rootfs, fresh
# HOME=/tmp/argus-home and stripped PATH (no host PATH, no pre-warmed caches,
# no interactive installs):
#   probe-argus-delivery.sh IMAGE                 (probe an existing project image)
#   probe-argus-delivery.sh --from-base BASE_IMG  (render, build & probe both Argus declarations + isolated headless Chromium, clean up)
#   probe-argus-delivery.sh --inside              (run checks in the current container)
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"

inside='
set -eu
test "$(id -u)" = 1000
expect_pnpm="${EXPECT_PNPM:-1}"
expect_chromium="${EXPECT_CHROMIUM:-1}"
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
for b in git make bash python3 uv node gitleaks argus-task argus-github-api argus-gitea-api; do
  command -v "$b" >/dev/null || { echo "missing required delivery tool: $b" >&2; exit 1; }
done

# Gitleaks exact pin + real offline git scan.
gl_ver="$(gitleaks version </dev/null)"
test "$gl_ver" = "8.30.1" || { echo "expected gitleaks 8.30.1, got: $gl_ver" >&2; exit 1; }

# Optional pnpm check (required when pnpm 10.0.0 is declared).
pnpm_ver="absent"
if [ "$expect_pnpm" = "1" ]; then
  command -v pnpm >/dev/null || { echo "missing required delivery tool: pnpm" >&2; exit 1; }
  pnpm_real="$(readlink -f "$(command -v pnpm)")"
  case "$pnpm_real" in
    *corepack*) echo "pnpm resolves to Corepack shim ($pnpm_real), not a standalone install" >&2; exit 1 ;;
  esac
  pnpm_out="$(pnpm --version </dev/null 2>&1)"
  test "$pnpm_out" = "10.0.0" || { echo "expected clean pnpm 10.0.0, got: $pnpm_out" >&2; exit 1; }
  pnpm_ver="$pnpm_out"
fi

# Required Chromium check (resolution, executable --version, browser env vars, negative missing-browser PATH check).
chromium_ver="skipped"
if [ "$expect_chromium" = "1" ]; then
  ch_bin="$(command -v chromium || command -v chromium-browser || command -v google-chrome || true)"
  test -n "$ch_bin" && test -x "$ch_bin" || { echo "missing required browser: chromium/chromium-browser/google-chrome" >&2; exit 1; }
  chromium_ver="$("$ch_bin" --version </dev/null)"
  printf "%s\n" "$chromium_ver" | grep -Eiq "(chromium|google chrome)[[:space:]]+[0-9]+\.[0-9]+" || {
    echo "unexpected chromium --version output: $chromium_ver" >&2; exit 1
  }
  test "${AGENT_BROWSER_EXECUTABLE_PATH:-}" = "/usr/bin/chromium" || {
    echo "expected AGENT_BROWSER_EXECUTABLE_PATH=/usr/bin/chromium, got: ${AGENT_BROWSER_EXECUTABLE_PATH:-}" >&2; exit 1
  }
  test "${PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH:-}" = "/usr/bin/chromium" || {
    echo "expected PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH=/usr/bin/chromium, got: ${PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH:-}" >&2; exit 1
  }
  test "${PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD:-}" = "1" || {
    echo "expected PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1, got: ${PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD:-}" >&2; exit 1
  }

  # Negative missing-browser regression: removing all browser commands from PATH must fail the probe.
  no_ch_bin="$d/no-chromium-bin"
  mkdir -p "$no_ch_bin"
  for bin_dir in /usr/local/lib/argus/bin /usr/local/bin /usr/bin /bin; do
    [ -d "$bin_dir" ] || continue
    for f in "$bin_dir"/*; do
      name="$(basename "$f")"
      case "$name" in
        chromium|chromium-browser|google-chrome) continue ;;
      esac
      [ -e "$no_ch_bin/$name" ] || ln -s "$f" "$no_ch_bin/$name" 2>/dev/null || true
    done
  done
  if PATH="$no_ch_bin" sh -c "bin=\"\$(command -v chromium || command -v chromium-browser || command -v google-chrome)\" && printf \"%s\\n\" \"\$bin\" && \"\$bin\" --version" >/dev/null 2>&1; then
    echo "negative test: chromium probe unexpectedly succeeded without browser binaries" >&2
    exit 1
  fi
fi

# Python 3.12+ discoverable offline by uv even when HOME != /home/node.
py_bin="$(uv python find 3.13 </dev/null 2>/dev/null || uv python find 3.12 </dev/null)"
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

# The repository pre-push hook runs in this container, before the push, without the session
# credentials (docs/specs/task-helpers.spec.md 3.14): a failing hook publishes nothing, a passing
# one publishes exactly the commit it was given. The forge itself is unreachable here.
mkdir "$repo/.githooks"
cat > "$repo/.githooks/pre-push" <<'"'"'EOF'"'"'
#!/bin/sh
{ echo "uid $(id -u)"; echo "args $*"; cat; env; } > hook.log
scratch="$(mktemp -d)" && git init -q "$scratch" && git -C "$scratch" commit -q --allow-empty -m x || exit 3
test -e .git/allow-push
EOF
chmod +x "$repo/.githooks/pre-push"
echo hook.log >> "$repo/.git/info/exclude"
/usr/bin/git -C "$repo" add .githooks
/usr/bin/git -C "$repo" commit -q -m "add repository hook"
/usr/bin/git -C "$repo" config core.hooksPath /usr/local/lib/argus/git-hooks
head="$(/usr/bin/git -C "$repo" rev-parse HEAD)"
deliver_hooked() {
  (cd "$repo" && HTTPS_PROXY="http://lease:canary@127.0.0.1:9" ARGUS_PROXY_TOKEN_ENGINE=canary \
    ARGUS_GIT_AUTHOR_NAME="Argus Probe" ARGUS_GIT_AUTHOR_EMAIL="probe@example.invalid" \
    ARGUS_REPOSITORY_URL="https://github.com/example/repo.git" \
    ARGUS_REPOSITORIES_JSON="{\"example\":\"https://github.com/example/repo.git\"}" \
    /usr/local/bin/argus-task deliver --base main 2>&1) || true
}
pushed_head() { /usr/bin/git -C "$bare" for-each-ref --format="%(objectname)" refs/heads/argus/task-probe; }
out="$(deliver_hooked)"
printf "%s" "$out" | grep -q "pre_push_failed" && test -z "$(pushed_head)" || {
  echo "a failing repository hook did not block the push: $out" >&2; exit 1
}
touch "$repo/.git/allow-push"
out="$(deliver_hooked)"
test "$(pushed_head)" = "$head" || { echo "the checked commit was not published: $out" >&2; exit 1; }
grep -qx "uid 1000" "$repo/hook.log" && grep -qx "args origin $bare" "$repo/hook.log" &&
  grep -Eqx "refs/heads/argus/task-probe $head refs/heads/argus/task-probe 0{40}" "$repo/hook.log" || {
  echo "unexpected hook input:" >&2; cat "$repo/hook.log" >&2; exit 1
}
if grep -q canary "$repo/hook.log"; then echo "the hook was given a session credential" >&2; exit 1; fi

echo "argus delivery toolchain ok (gitleaks=$gl_ver pnpm=$pnpm_ver python=$("$py_bin" --version) chromium=$chromium_ver)"
'

if [[ "${1:-}" == --inside ]]; then
  exec bash -c "$inside"
fi

run_inside_container() {
  local img="$1"
  local expect_pnpm="$2"
  local expect_chromium="$3"
  docker run --rm --network none --user 1000:1000 --read-only \
    --cap-drop=ALL --security-opt no-new-privileges \
    --tmpfs /tmp:rw,exec,nosuid,size=512m \
    -e "EXPECT_PNPM=$expect_pnpm" \
    -e "EXPECT_CHROMIUM=$expect_chromium" \
    --entrypoint bash "$img" -c "$inside"
}

if [[ "${1:-}" == --from-base ]]; then
  base="${2:?usage: probe-argus-delivery.sh --from-base BASE_IMAGE}"
  derived_deployed="argus-delivery-probe:ci-deployed-$$"
  derived_pnpm="argus-delivery-probe:ci-pnpm-$$"
  derived_preserve="argus-delivery-probe:ci-preserve-$$"
  # These images never leave this machine, so their layers are not worth compressing.
  local_only=(--output "type=image,compression=uncompressed,unpack=true")
  ctx_deployed="$(mktemp -d)"
  ctx_pnpm="$(mktemp -d)"
  cleanup() {
    rm -rf "$ctx_deployed" "$ctx_pnpm"
    docker rmi -f "$derived_preserve" "$derived_pnpm" "$derived_deployed" >/dev/null 2>&1 || true
  }
  trap cleanup EXIT
  if command -v uv >/dev/null 2>&1; then
    py_cmd=(uv run --project "$root" python)
  else
    py_cmd=(env "PYTHONPATH=$root/packages/core/src" python3)
  fi

  # Render both Argus declarations and verify unrelated projects receive no chromium/pnpm layers.
  "${py_cmd[@]}" - "$ctx_deployed" "$ctx_pnpm" <<'PY'
import sys
from pathlib import Path
from argus_core.runtime import ComponentRef, RuntimeSpec, helper_bytes, render_dockerfile, resolve

ctx_deployed, ctx_pnpm = Path(sys.argv[1]), Path(sys.argv[2])

unrelated = resolve(
    "unrelated",
    RuntimeSpec(
        components=[
            ComponentRef(id="git"),
            ComponentRef(id="node", version="22"),
            ComponentRef(id="python", version="3.13"),
            ComponentRef(id="gitleaks", version="8.30.1"),
        ]
    ),
)
unrelated_df = render_dockerfile(unrelated)
assert "chromium" not in unrelated_df.lower(), "unrelated project must not get chromium layer"
assert "pnpm" not in unrelated_df.lower(), "unrelated project must not get pnpm layer"

deployed_components = [
    ComponentRef(id="python", version="3.13"),
    ComponentRef(id="node", version="22"),
    ComponentRef(id="git"),
    ComponentRef(id="chromium", required=True),
    ComponentRef(id="gitleaks", version="8.30.1"),
]
deployed_recipe = resolve("argus", RuntimeSpec(components=deployed_components))
deployed_df = render_dockerfile(deployed_recipe)
assert "pnpm" not in deployed_df.lower(), "deployed declaration must not add pnpm layer"
(ctx_deployed / "Dockerfile").write_text(deployed_df)
(ctx_deployed / "argus-test-services").write_bytes(helper_bytes())

pnpm_recipe = resolve(
    "argus",
    RuntimeSpec(components=[*deployed_components, ComponentRef(id="pnpm", version="10.0.0")]),
)
(ctx_pnpm / "Dockerfile").write_text(render_dockerfile(pnpm_recipe))
(ctx_pnpm / "argus-test-services").write_bytes(helper_bytes())
PY

  # Negative check: argus-worker-agent base must remain lean (no browser) and fail the chromium probe.
  base_worker_label="$(docker image inspect --format '{{index .Config.Labels "dev.argus.worker-agent"}}' "$base" 2>/dev/null || true)"
  if [[ -n "$base_worker_label" ]]; then
    "${py_cmd[@]}" - "$base" <<'PY'
import re
import subprocess
import sys
from argus_core.runtime import ComponentRef, RuntimeSpec, probes, resolve

base = sys.argv[1]
probe = next(p for p in probes(resolve("argus", RuntimeSpec(components=[ComponentRef(id="chromium")]))) if p.name == "chromium")
res = subprocess.run(
    [
        "docker", "run", "--rm", "--network", "none", "--user", "1000:1000", "--read-only",
        "--cap-drop=ALL", "--security-opt", "no-new-privileges",
        "--tmpfs", "/tmp:rw,exec,nosuid,size=512m",
        "--pids-limit", "512", "--memory", "2g",
        "-e", "HOME=/home/node", "-e", "UV_CACHE_DIR=/tmp/uv-cache",
        "--entrypoint", probe.argv[0], base, *probe.argv[1:],
    ],
    capture_output=True,
    text=True,
    check=False,
)
out = res.stdout + res.stderr
if res.returncode == 0 and re.search(probe.pattern, out, re.M):
    raise SystemExit(f"negative check failed: base image {base} unexpectedly passed chromium probe: {out}")
print(f"negative base check ok: {base} fails chromium probe as expected (rc={res.returncode})")
PY
  fi

  # 1. Build and probe the unchanged deployed declaration (Python 3.13, Node 22, git, chromium, Gitleaks 8.30.1).
  docker build --build-arg "BASE=$base" --provenance=false --sbom=false "${local_only[@]}" -t "$derived_deployed" "$ctx_deployed"
  "${py_cmd[@]}" - "$derived_deployed" "deployed" <<'PY'
import re
import subprocess
import sys
from argus_core.runtime import ComponentRef, RuntimeSpec, probes, resolve

img, mode = sys.argv[1], sys.argv[2]
components = [
    ComponentRef(id="python", version="3.13"),
    ComponentRef(id="node", version="22"),
    ComponentRef(id="git"),
    ComponentRef(id="chromium", required=True),
    ComponentRef(id="gitleaks", version="8.30.1"),
]
if mode == "pnpm":
    components.append(ComponentRef(id="pnpm", version="10.0.0"))
recipe = resolve("argus", RuntimeSpec(components=components))
for probe in probes(recipe):
    res = subprocess.run(
        [
            "docker", "run", "--rm", "--network", "none", "--user", "1000:1000", "--read-only",
            "--cap-drop=ALL", "--security-opt", "no-new-privileges",
            "--tmpfs", "/tmp:rw,exec,nosuid,size=512m",
            "--pids-limit", "512", "--memory", "2g",
            "-e", "HOME=/home/node", "-e", "UV_CACHE_DIR=/tmp/uv-cache",
            "--entrypoint", probe.argv[0], img, *probe.argv[1:],
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    out = (res.stdout + res.stderr).strip()
    if res.returncode != 0 or not re.search(probe.pattern, out, re.M):
        raise SystemExit(f"probe {probe.name} failed on {img} (rc={res.returncode}): {out}")
    print(f"probe {mode}/{probe.name}: ok ({out.splitlines()[-1]})")
PY
  "$here/probe-worker-tools.sh" "$derived_deployed"
  run_inside_container "$derived_deployed" 0 1

  # 2. Build and probe the deployed declaration + pnpm 10.0.0 (coexistence with Gitleaks + Chromium).
  docker build --build-arg "BASE=$base" --provenance=false --sbom=false "${local_only[@]}" -t "$derived_pnpm" "$ctx_pnpm"
  "${py_cmd[@]}" - "$derived_pnpm" "pnpm" <<'PY'
import re
import subprocess
import sys
from argus_core.runtime import ComponentRef, RuntimeSpec, probes, resolve

img, mode = sys.argv[1], sys.argv[2]
components = [
    ComponentRef(id="python", version="3.13"),
    ComponentRef(id="node", version="22"),
    ComponentRef(id="git"),
    ComponentRef(id="chromium", required=True),
    ComponentRef(id="gitleaks", version="8.30.1"),
    ComponentRef(id="pnpm", version="10.0.0"),
]
recipe = resolve("argus", RuntimeSpec(components=components))
for probe in probes(recipe):
    res = subprocess.run(
        [
            "docker", "run", "--rm", "--network", "none", "--user", "1000:1000", "--read-only",
            "--cap-drop=ALL", "--security-opt", "no-new-privileges",
            "--tmpfs", "/tmp:rw,exec,nosuid,size=512m",
            "--pids-limit", "512", "--memory", "2g",
            "-e", "HOME=/home/node", "-e", "UV_CACHE_DIR=/tmp/uv-cache",
            "--entrypoint", probe.argv[0], img, *probe.argv[1:],
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    out = (res.stdout + res.stderr).strip()
    if res.returncode != 0 or not re.search(probe.pattern, out, re.M):
        raise SystemExit(f"probe {probe.name} failed on {img} (rc={res.returncode}): {out}")
    print(f"probe {mode}/{probe.name}: ok ({out.splitlines()[-1]})")
PY
  "$here/probe-worker-tools.sh" "$derived_pnpm"
  run_inside_container "$derived_pnpm" 1 1

  # 3. NanoClaw preservation: deriving on top of a base that already has /usr/bin/chromium
  # must preserve the preinstalled browser untouched while adding standalone pnpm 10.0.0.
  before_ch="$(docker run --rm --network none --user 1000:1000 --read-only --cap-drop=ALL --security-opt no-new-privileges --entrypoint sh "$derived_deployed" -c 'sha256sum /usr/bin/chromium /usr/lib/chromium/chromium')"
  docker build --build-arg "BASE=$derived_deployed" --provenance=false --sbom=false "${local_only[@]}" -t "$derived_preserve" "$ctx_pnpm"
  after_ch="$(docker run --rm --network none --user 1000:1000 --read-only --cap-drop=ALL --security-opt no-new-privileges --entrypoint sh "$derived_preserve" -c 'sha256sum /usr/bin/chromium /usr/lib/chromium/chromium')"
  test "$before_ch" = "$after_ch" || {
    echo "preinstalled chromium was unexpectedly replaced when deriving from browser-bearing base" >&2
    exit 1
  }
  run_inside_container "$derived_preserve" 1 1
  echo "preinstalled-browser preservation ok"

  # 4. Headless Chromium local page proof in the supported isolated browser-helper runtime
  # (sandbox ON, no --no-sandbox, uid 1000, read-only rootfs, cap-drop=ALL, network=none).
  python3 "$root/scripts/browser_helper_smoke.py" check >/dev/null
  # First prove default-seccomp container safeguards remain intact (headless without --no-sandbox fails closed).
  set +e
  neg_sb="$(docker run --rm --network none --user 1000:1000 --read-only \
    --cap-drop=ALL --security-opt no-new-privileges \
    --tmpfs /tmp:rw,exec,nosuid,size=512m --shm-size=512m \
    -e HOME=/tmp/home -e XDG_CONFIG_HOME=/tmp/config \
    --entrypoint /bin/sh "$derived_deployed" -c \
    'mkdir -p /tmp/home /tmp/config; chromium --headless=new --disable-gpu --user-data-dir=/tmp/chrome-neg --no-first-run --disable-crash-reporter --dump-dom "data:text/html,<h1>x</h1>"' 2>&1)"
  neg_rc=$?
  set -e
  test "$neg_rc" -ne 0 || {
    echo "safeguard regression: Chromium ran without namespace sandbox under default seccomp" >&2
    exit 1
  }
  printf "%s" "$neg_sb" | grep -qi "No usable sandbox" || {
    echo "unexpected default-seccomp headless failure: $neg_sb" >&2
    exit 1
  }
  echo "default-seccomp safeguard check ok (Chromium fails closed without browser-helper seccomp)"

  # Now run the supported isolated browser-helper smoke (sandbox ON, all 19 assertions).
  docker run --rm --pull=never \
    --user=1000:1000 --cap-drop=ALL \
    --security-opt=no-new-privileges \
    --security-opt="seccomp=$root/deploy/browser-helper/seccomp/chromium-userns.json" \
    --security-opt=apparmor=docker-default \
    --network=none --read-only --ipc=private \
    --tmpfs=/tmp:rw,exec,nosuid,size=512m --shm-size=1024m \
    --memory=2g --memory-swap=2g --pids-limit=512 --cpus=2 --ulimit=core=0 \
    -e HOME=/tmp/home -e XDG_CONFIG_HOME=/tmp/config \
    -v "$root/deploy/browser-helper/smoke.mjs:/probe/smoke.mjs:ro" \
    --entrypoint=/bin/sh "$derived_deployed" -c \
    'mkdir -p /tmp/home /tmp/config /tmp/out/downloads; exec timeout -k 5 90 node /probe/smoke.mjs /tmp/out'
  echo "isolated headless chromium smoke ok"
  exit 0
fi

image="${1:?usage: probe-argus-delivery.sh IMAGE | --from-base BASE_IMAGE | --inside}"
run_inside_container "$image" "${EXPECT_PNPM:-1}" "${EXPECT_CHROMIUM:-1}"
