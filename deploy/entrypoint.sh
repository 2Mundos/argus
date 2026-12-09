#!/bin/sh
# Without LITESTREAM_REPLICA_URL, run Argus directly (Litestream is optional).
# With it: restore if the database is missing and a replica exists, then run Argus
# as a child of `litestream replicate` so the WAL is shipped continuously.
set -eu

# Native workers (credential-proxy.spec.md 3.4): the launcher passes only a port.
# Bind the container's own address, never a wildcard (the API refuses one).
if [ -n "${ARGUS_CREDENTIAL_PROXY_PORT:-}" ] && [ -z "${ARGUS_CREDENTIAL_PROXY_BIND:-}" ]; then
  ip=$(hostname -i 2>/dev/null | awk '{print $1}')
  [ -n "$ip" ] || { echo "argus: cannot resolve the container address for the credential proxy" >&2; exit 1; }
  export ARGUS_CREDENTIAL_PROXY_BIND="$ip:$ARGUS_CREDENTIAL_PROXY_PORT"
fi

if [ -z "${LITESTREAM_REPLICA_URL:-}" ]; then
  exec "$@"
fi

litestream restore -config /etc/litestream.yml \
  -if-db-not-exists -if-replica-exists "${ARGUS_DATA_DIR}/argus.db"
exec litestream replicate -config /etc/litestream.yml -exec "$*"
