#!/usr/bin/env bash
# Offline probe of the everyday and base delivery worker tools in an agent image,
# run as uid 1000 with no network and a fresh HOME: presence of rg, jq, wget, patch,
# git, make, bash, python3, uv, node, gitleaks (8.30.1) and Argus helpers, plus one
# representative operation each. Works on any tools-layer or argus-worker-agent image,
# and any project image derived from it.
#   probe-worker-tools.sh IMAGE          (docker run --network none --user 1000:1000)
#   probe-worker-tools.sh --inside       (the checks, in the current container)
set -euo pipefail
inside='
set -eu
test "$(id -u)" = 1000
d=$(mktemp -d)
trap "rm -rf \"$d\"" EXIT
export HOME="$d/home"
export XDG_CACHE_HOME="$HOME/.cache"
export XDG_DATA_HOME="$HOME/.local/share"
export XDG_CONFIG_HOME="$HOME/.config"
export PATH="/usr/local/lib/argus/bin:/usr/local/bin:/usr/bin:/bin"
mkdir -p "$HOME"
for b in rg jq wget patch git make bash python3 uv node gitleaks argus-task argus-github-api argus-gitea-api; do
  command -v "$b" >/dev/null || { echo "missing $b" >&2; exit 1; }
done
cd "$d"
printf "alpha\nbeta\n" > a.txt
rg -q beta a.txt
test "$(printf "{\"k\":[1,2]}" | jq -c ".k|add")" = 3
cp a.txt b.txt; printf "gamma\n" >> b.txt
diff -u a.txt b.txt > c.diff || true
patch -s a.txt < c.diff
cmp a.txt b.txt
wget --version >/dev/null
if wget -q -T 2 -t 1 -O /dev/null http://127.0.0.1:9/ 2>/dev/null; then echo "wget unexpectedly succeeded" >&2; exit 1; fi
gl_ver="$(gitleaks version)"
test "$gl_ver" = "8.30.1" || { echo "unexpected gitleaks version: $gl_ver" >&2; exit 1; }
repo="$d/repo"
mkdir -p "$repo"
/usr/bin/git -C "$repo" init -q -b main
/usr/bin/git -C "$repo" config user.name "Probe"
/usr/bin/git -C "$repo" config user.email "probe@example.invalid"
printf "hello\n" > "$repo/readme.txt"
/usr/bin/git -C "$repo" add readme.txt
/usr/bin/git -C "$repo" commit -q -m "seed"
gitleaks git --no-banner --redact "$repo" >/dev/null
git --version >/dev/null
make --version >/dev/null
python3 --version >/dev/null
uv --version >/dev/null
node --version >/dev/null
argus-task --help >/dev/null
echo "worker tools ok"
'
if [[ "${1:-}" == --inside ]]; then exec bash -c "$inside"; fi
image="${1:?usage: probe-worker-tools.sh IMAGE | --inside}"
exec docker run --rm --network none --user 1000:1000 --read-only \
  --cap-drop=ALL --security-opt no-new-privileges \
  --tmpfs /tmp:rw,exec,nosuid,size=256m \
  --entrypoint bash "$image" -c "$inside"
