#!/bin/sh
# Prove on a real Docker engine that `deploy/argus` moves the data volume between the image's
# user and the launcher's user (docs/specs/launcher.spec.md 3.12), that Argus can then
# preserve a private task workspace, and that workspace cleanup works on the launcher's bind
# mounts (docs/specs/workspace-cleanup.spec.md 3.9). Usage: launcher_volume_proof.sh API_IMAGE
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
	docker rm -f "$name" "$name-other" >/dev/null 2>&1 || true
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

# Workspace cleanup of a native slot, as the launcher mounts it. This script stands in for the
# supervisor: `native` keeps running, `native-2` exits with unpublished work.
url=http://127.0.0.1:${PROOF_PORT:-18765}/api
post() { # TOKEN PATH JSON
	curl -fsS -X POST -H "Authorization: Bearer $1" -H 'Content-Type: application/json' -d "$3" "$url/$2"
}
sync() { # CHILDREN
	sup=$(sed -n "s/^ARGUS_SUPERVISOR_TOKEN='\(.*\)'$/\1/p" "$ARGUS_HOME/worker-supervisor.env")
	post "$sup" pools/native/supervisor/sync "{\"node_id\": \"proof\", \"children\": [$1]}"
}
id_of() { # SLOT, from a sync response on standard input
	python3 -c 'import json, sys
print(next(s["instance_id"] for s in json.load(sys.stdin)["start"] if s["slot"] == sys.argv[1]))' "$1"
}
clean() { # DRY_RUN: one run to its end; prints its row
	for _ in 1 2 3 4 5; do # the background loop may hold the only slot for a moment
		if out=$(post "$token" fleet/workspace-cleanup/run "{\"dry_run\": $1, \"wait_s\": 30}"); then
			printf '%s' "$out" | python3 -c 'import json, sys
print(json.dumps(json.load(sys.stdin)["last_run"]))'
			return 0
		fi
		sleep 2
	done
	return 1
}
outcome() { # INSTANCE: "status reason" of its audit row
	curl -fsS -H "Authorization: Bearer $token" "$url/fleet/workspace-cleanup/instances?limit=100" |
		python3 -c 'import json, sys
print(*(i["status"] + " " + i["reason"] for i in json.load(sys.stdin)["items"] if i["name"] == sys.argv[1]))' "$1"
}
expect() { # WANT GOT WHAT
	[ "$1" = "$2" ] || fail "$3: got '$2', not '$1'"
}

archive=$root/archive
mkdir -m 770 "$archive"
cat >"$ARGUS_HOME/extra.env" <<EOF
ARGUS_WORKSPACE_CLEANUP_ARCHIVE_ROOT=$archive
ARGUS_WORKSPACE_CLEANUP_MIN_AGE_HOURS=0
ARGUS_WORKSPACE_CLEANUP_LOW_DISK_BYTES=0
EOF
if argus up --no-tray >/dev/null 2>"$root/refused"; then fail "a group-writable archive was accepted"; fi
grep -q "writable by that user alone" "$root/refused" || fail "the refusal does not say why"
docker exec "$name" true || fail "a refused archive stopped Argus"
echo "ok: an unsafe archive root is refused while Argus keeps running"
chmod 700 "$archive"
argus up --no-tray >/dev/null

post "$token" pools/native/scale '{"desired_replicas": 2}' >/dev/null
started=$(sync "")
live=$(printf '%s' "$started" | id_of native)
ended=$(printf '%s' "$started" | id_of native-2)
slots=$XDG_DATA_HOME/argus/workspaces
repo=$slots/native-2/task-workspaces/22222222-2222-4222-8222-222222222222
mkdir -p "$repo"
git -C "$repo" init -q
echo "committed here only" >"$repo/commit.txt"
git -C "$repo" add commit.txt
git -C "$repo" -c user.name=proof -c user.email=proof@example.invalid commit -qm local
echo staged >"$repo/staged.txt"
git -C "$repo" add staged.txt
echo unstaged >>"$repo/commit.txt"
echo untracked >"$repo/untracked.txt"
post "$token" pools/native/scale '{"desired_replicas": 1}' >/dev/null
sync "{\"instance_id\": \"$live\", \"slot\": \"native\", \"state\": \"running\"},
	{\"instance_id\": \"$ended\", \"slot\": \"native-2\", \"state\": \"exited\"}" >/dev/null

dry=$(clean true) || fail "the dry run did not start"
expect "eligible wip_found" "$(outcome "$ended")" "the dry run of the ended slot ($dry)"
expect "preserved not_terminated" "$(outcome "$live")" "the dry run of the live slot ($dry)"
[ -d "$repo" ] && [ -z "$(ls -A "$archive")" ] || fail "a dry run changed something"
echo "ok: a dry run lists the ended native workspace: $dry"

docker run -d --name "$name-other" -v "$slots:$slots" --entrypoint sleep "$image" 600 >/dev/null
clean true >/dev/null
expect "blocked container_mount" "$(outcome "$ended")" "another container that mounts the root"
docker rm -f "$name-other" >/dev/null
echo "ok: the root mounted by another container still blocks"

echo ARGUS_WORKSPACE_CLEANUP_ENABLED=true >>"$ARGUS_HOME/extra.env"
argus up --no-tray >/dev/null
real=$(clean false) || fail "the real run did not start"
expect "cleaned archived" "$(outcome "$ended")" "the real run ($real)"
[ ! -e "$slots/native-2" ] || fail "the ended workspace is still there"
[ "$(cat "$workspace/note.txt")" = "unpublished work" ] || fail "the live workspace changed"
[ "$(find "$archive" ! -user "$(id -u)" | wc -l)" = 0 ] || fail "the archive has files of another user"

argus up --no-tray >/dev/null # another container: the archive is the host's directory
run=$(ls "$archive/$ended")
docker exec "$name" python -m argus_api.fleet.workspace_restore "$archive/$ended/$run" /tmp/restored >/dev/null ||
	fail "the archive does not restore in a new container"
back=/tmp/restored/task-workspaces/22222222-2222-4222-8222-222222222222
got=$(docker exec "$name" sh -c "cd $back && git log --format=%s && git diff --cached --name-only &&
	git diff --name-only && cat commit.txt untracked.txt")
expect "local
staged.txt
commit.txt
committed here only
unstaged
untracked" "$got" "the restored work"
echo "ok: a real run archives the work before it deletes, and a new container restores it"

# A change that stopped half-way: some files moved, the marker and /data itself left behind.
docker stop "$name" >/dev/null
docker run --rm --user 0:0 -v "$name:/data" --entrypoint sh "$image" -c \
	"chown $nobody /data /data/argus.db && printf %s $me >/data/.argus-owner-change"
argus up --no-tray >/dev/null
owned "$me" "an interrupted change is finished by the next start"

argus worker remove >/dev/null
owned "$nobody" "worker remove gives the volume back to the image's user"
