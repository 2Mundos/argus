#!/bin/sh
# Prove on a real Docker engine that `deploy/argus` moves the data volume between the image's
# user and the launcher's user (docs/specs/launcher.spec.md 3.12), and that Argus can then
# preserve a private task workspace. Usage: launcher_volume_proof.sh API_IMAGE
# Everything it makes is named `argus-proof-<pid>` or lives in one temporary directory.
set -eu
image=${1:?usage: launcher_volume_proof.sh API_IMAGE}
[ "$(id -u)" != 0 ] || { echo "run it as a normal user" >&2; exit 2; }
repo=$(cd "$(dirname "$0")/.." && pwd)
name=argus-proof-$$
tag=v99.0.0
# Not under /tmp: on Docker Desktop only the home directory is shared with the engine.
root=$(mktemp -d "$HOME/.$name.XXXXXX")
export HOME="$root/home" ARGUS_HOME="$root/config" XDG_DATA_HOME="$root/data" NO_COLOR=1
export DOCKER_CONFIG="$root/docker"
mkdir -p "$HOME" "$ARGUS_HOME" "$XDG_DATA_HOME" "$DOCKER_CONFIG" "$root/bin"
cleanup() {
	rc=$?
	[ "$rc" = 0 ] || docker logs --tail 30 "$name" 2>&1 || true
	[ ! -s "$ARGUS_HOME/worker-supervisor.pid" ] || kill "$(cat "$ARGUS_HOME/worker-supervisor.pid")" 2>/dev/null || true
	docker rm -f "$name" >/dev/null 2>&1 || true
	docker volume rm "$name" >/dev/null 2>&1 || true
	docker rmi "$name/argus:$tag" "$name/argus-worker-agent:$tag" >/dev/null 2>&1 || true
	rm -rf "$root"
	exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

docker tag "$image" "$name/argus:$tag"
docker tag "$image" "$name/argus-worker-agent:$tag" # never started here
printf '#!/bin/sh\nexec sleep 600\n' >"$root/bin/argus-worker"
chmod 755 "$root/bin/argus-worker"
PATH="$root/bin:$PATH"
cat >"$ARGUS_HOME/argus.env" <<EOF
ARGUS_IMAGE='$name/argus'
ARGUS_VERSION='$tag'
ARGUS_PORT='${PROOF_PORT:-18765}'
ARGUS_CONTAINER='$name'
ARGUS_VOLUME='$name'
EOF

argus() { sh "$repo/deploy/argus" "$@"; }
fail() { echo "FAILED: $*" >&2; exit 1; }
# owned UID:GID WHAT: Argus runs as that user, is ready, and every file on the volume is its own.
owned() {
	got=$(docker exec "$name" sh -c 'echo "$(id -u):$(id -g)"')
	[ "$got" = "$1" ] || fail "$2: Argus runs as $got, not $1"
	odd=$(docker run --rm --user 0:0 -v "$name:/data" --entrypoint find "$image" /data \
		! \( -uid "${1%:*}" -gid "${1#*:}" \))
	[ -z "$odd" ] || fail "$2: not owned by $1: $odd"
	docker exec "$name" sh -c 'test -w "$HOME" && cat /data/admin-token >/dev/null' ||
		fail "$2: no writable HOME or no admin token"
	argus backup >/dev/null || fail "$2: an online backup failed"
	echo "ok: $2"
}
me=$(id -u):$(id -g)
nobody=65534:65534

argus up --no-tray --docker >/dev/null
owned "$nobody" "a new install runs as the image's user"
token=$(docker exec "$name" cat /data/admin-token)

argus worker setup -y >/dev/null
owned "$me" "worker setup moves the volume to the launcher's user"
[ "$token" = "$(docker exec "$name" cat /data/admin-token)" ] || fail "the data changed"

# A 0700 task workspace of the launcher's user, preserved by the code the API runs.
task=11111111-1111-4111-8111-111111111111
group=$XDG_DATA_HOME/argus/workspaces/native
store=$XDG_DATA_HOME/argus/workspace-recovery
workspace=$group/task-workspaces/$task
mkdir -p "$workspace"
chmod 700 "$group" "$group/task-workspaces" "$workspace"
git -C "$workspace" init -q
echo "unpublished work" >"$workspace/note.txt"
cat >"$group/provenance.json" <<EOF
{"task_id": "$task", "attempt": 1, "claim_id": 1, "agent_id": "a", "owner_node_id": null,
 "source_instance_id": "native", "repository_url": "https://example.test/r.git",
 "branch": "argus/task-11111111", "preserved_at": "2026-12-24T00:00:00+00:00", "preserved_by": "proof"}
EOF
recovery="python -m argus_api.fleet.task_workspace_recovery"
# shellcheck disable=SC2086
docker exec "$name" $recovery preserve "$group" "$task" "$store" "$group/provenance.json" >/dev/null ||
	fail "Argus could not preserve a private workspace"
# shellcheck disable=SC2086
docker exec "$name" $recovery list "$store" "$task" | grep -q '"has_wip": true' ||
	fail "Argus does not list what it preserved"
[ "$(find "$store" ! -user "$(id -u)" | wc -l)" = 0 ] || fail "the store has files of another user"
echo "ok: Argus preserves a private workspace, and the launcher's user owns the archive"

# A change that stopped half-way: some files moved, the marker and /data itself left behind.
docker stop "$name" >/dev/null
docker run --rm --user 0:0 -v "$name:/data" --entrypoint sh "$image" -c \
	"chown $nobody /data /data/argus.db && printf %s $me >/data/.argus-owner-change"
argus up --no-tray >/dev/null
owned "$me" "an interrupted change is finished by the next start"

argus worker remove >/dev/null
owned "$nobody" "worker remove gives the volume back to the image's user"
