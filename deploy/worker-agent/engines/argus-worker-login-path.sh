# Argus worker login-shell PATH (worker-lifecycle 3.8).
# Sourced from /etc/profile.d after Debian /etc/profile resets PATH for non-root
# users. Restores the same order container-runner sets on agent.env.PATH: the
# protected git wrapper first, then PNPM_HOME when absent, then the profile PATH.
ARGUS_BIN=/usr/local/lib/argus/bin
_engine=${PNPM_HOME:-/pnpm}

_path_prepend() {
  _dir=$1
  _base=$2
  case ":${_base}:" in
    *:"${_dir}":*) printf '%s' "$_base" ;;
    *) printf '%s:%s' "$_dir" "$_base" ;;
  esac
}

_base=$PATH
_base=$(_path_prepend "$_engine" "$_base")
PATH=$(_path_prepend "$ARGUS_BIN" "$_base")
export PATH
unset ARGUS_BIN _engine _base _dir _path_prepend