#!/bin/sh
# Install the argus launcher (docs/specs/launcher.spec.md).
#   curl -fsSL https://github.com/2Mundos/argus/releases/latest/download/install.sh | sh
# Set ARGUS_VERSION=vX.Y.Z (for sh, after the pipe) to pin a release.
# It fetches the launcher of the newest (or the pinned) release; it installs nothing else.
# No Docker needed: remote-only use (`argus tray --url https://host`) never touches images.
set -eu

REPO=${ARGUS_REPO:-2Mundos/argus}
IMAGE=${ARGUS_IMAGE:-ghcr.io/2mundos/argus}
BIN_DIR=${ARGUS_BIN_DIR:-$HOME/.local/bin}

# -- terminal progress ---------------------------------------------------------
# Same contract as deploy/argus (launcher spec 3.11): fancy output (spinner,
# step lines, notes) goes to stderr and only on a terminal; ARGUS_FANCY=1/0
# overrides the terminal check, NO_COLOR always wins. Duplicated here because
# install.sh is fetched and run on its own.
FANCY=0
case ${ARGUS_FANCY:-} in
1) FANCY=1 ;;
0) FANCY=0 ;;
'') [ -t 1 ] && [ -t 2 ] && [ -z "${NO_COLOR:-}" ] && [ "${TERM:-}" != dumb ] && FANCY=1 ;;
esac
[ -z "${NO_COLOR:-}" ] || FANCY=0
CMD_START=$(date +%s)
SPIN_PID=
STEP_LABEL=
STEP_START=0
SPIN_UTF8=1
SPIN_OK='✓'
SPIN_FAIL='✗'
case ${LC_ALL:-${LANG:-}} in
*[Uu][Tt][Ff]-8 | *[Uu][Tt][Ff]8) ;;
'') ;;
*) SPIN_UTF8=0; SPIN_OK='ok'; SPIN_FAIL='x' ;;
esac

fmt_elapsed() {
	if [ "$1" -lt 60 ]; then
		printf '%ss' "$1"
	elif [ "$1" -lt 3600 ]; then
		printf '%dm%02ds' $(( $1 / 60 )) $(( $1 % 60 ))
	else
		printf '%dh%02dm' $(( $1 / 3600 )) $(( $1 % 3600 / 60 ))
	fi
}

total_elapsed() { fmt_elapsed $(( $(date +%s) - CMD_START )); }

spin_frame() {
	if [ "$SPIN_UTF8" = 1 ]; then
		case $(( $1 % 10 )) in
		0) printf '⠋' ;;
		1) printf '⠙' ;;
		2) printf '⠹' ;;
		3) printf '⠸' ;;
		4) printf '⠼' ;;
		5) printf '⠴' ;;
		6) printf '⠦' ;;
		7) printf '⠧' ;;
		8) printf '⠇' ;;
		*) printf '⠏' ;;
		esac
	else
		case $(( $1 % 4 )) in
		0) printf '|' ;;
		1) printf '/' ;;
		2) printf '-' ;;
		*) printf '%s' '\' ;;
		esac
	fi
}

spin_stop() {
	[ -n "$SPIN_PID" ] || return 0
	kill "$SPIN_PID" 2>/dev/null || true
	wait "$SPIN_PID" 2>/dev/null || true
	SPIN_PID=
	printf '\r\033[K' >&2
}

step_begin() {
	[ "$FANCY" = 1 ] || return 0
	spin_stop
	first=$(printf '%.1s' "$1" | tr '[:lower:]' '[:upper:]')
	STEP_LABEL="$first${1#?}"
	STEP_START=$(date +%s)
	printf '\r\033[2m%s\033[0m %s' "$(spin_frame 0)" "$STEP_LABEL" >&2
	(
		i=1
		while :; do
			printf '\r\033[2m%s\033[0m %s' "$(spin_frame "$i")" "$STEP_LABEL" >&2
			i=$((i + 1))
			sleep 0.1 2>/dev/null || sleep 1
		done
	) &
	SPIN_PID=$!
}

step_done() {
	[ "$FANCY" = 1 ] || return 0
	spin_stop
	printf '\033[32m%s\033[0m %s' "$SPIN_OK" "$STEP_LABEL" >&2
	[ $# -eq 0 ] || printf ' \033[2m%s\033[0m' "$1" >&2
	printf ' \033[2m(%s)\033[0m\n' "$(fmt_elapsed $(( $(date +%s) - STEP_START )))" >&2
	STEP_LABEL=
}

step_fail() {
	[ "$FANCY" = 1 ] || return 0
	[ -n "$STEP_LABEL" ] || return 0
	spin_stop
	printf '\033[31m%s\033[0m %s \033[2mfailed\033[0m\n' "$SPIN_FAIL" "$STEP_LABEL" >&2
	STEP_LABEL=
}

note() {
	[ "$FANCY" = 1 ] || return 0
	printf '  \033[2m%s\033[0m\n' "$*" >&2
}

die() {
	step_fail
	printf 'install: %s\n' "$*" >&2
	exit 1
}

command -v curl >/dev/null || die "curl is required"
# docker is only the fallback source for the launcher; container commands need it later.

if [ -n "${ARGUS_VERSION:-}" ]; then
	version=$ARGUS_VERSION
else
	step_begin "finding the newest release"
	version=$(curl -fsSI "https://github.com/$REPO/releases/latest" |
		tr -d '\r' | sed -n 's|^[Ll]ocation: .*/tag/\(v[0-9.]*\)$|\1|p')
	[ -n "$version" ] || die "could not find the newest release of $REPO"
	step_done "$version"
fi

mkdir -p "$BIN_DIR"
tmp=$BIN_DIR/argus.new.$$
step_begin "downloading argus $version"
if curl -fsSL "https://raw.githubusercontent.com/$REPO/$version/deploy/argus" >"$tmp" 2>/dev/null; then
	step_done "$version"
elif command -v docker >/dev/null 2>&1; then
	step_fail
	step_begin "pulling $IMAGE:$version"
	if ! docker pull "$IMAGE:$version" >/dev/null 2>&1; then
		rm -f "$tmp"
		die "could not pull $IMAGE:$version; check the network and retry"
	fi
	docker run --rm --entrypoint cat "$IMAGE:$version" /app/bin/argus >"$tmp" 2>/dev/null || {
		rm -f "$tmp"
		die "$IMAGE:$version predates the launcher; use the docker run in the README until the next release"
	}
	step_done "$version"
else
	rm -f "$tmp"
	die "could not fetch the launcher for $version; check the network and retry"
fi
step_begin "installing argus $version"
sh -n "$tmp" || {
	rm -f "$tmp"
	die "the launcher in $IMAGE:$version does not parse"
}
chmod 755 "$tmp"
mv "$tmp" "$BIN_DIR/argus"
step_done "$BIN_DIR/argus"

printf 'Installed argus (%s) to %s/argus\n' "$version" "$BIN_DIR"
note "done in $(total_elapsed)"
case :$PATH: in
*:"$BIN_DIR":*) ;;
*) printf 'Add %s to your PATH, then run: argus up\n' "$BIN_DIR" && exit 0 ;;
esac
printf 'Next: argus up    (add --docker to run workers on this machine)\n'
printf 'Or watch a remote Argus with no local install: argus tray --url https://host\n'
