# argus-worker

Host-native Argus worker ([native worker spec](../../docs/specs/native-worker.spec.md)). It registers with Argus, claims one task at a time, runs the task agent
in a locked-down Docker container and reports the outcome over the existing REST
API. It imports nothing from `argus_api`; the wire models come from `argus-core`.

## Modules

| Module | Role |
| --- | --- |
| `cli.py`, `config.py` | `argus-worker` entrypoint, environment settings, SIGTERM/SIGINT stop, SIGUSR1 drain |
| `api_client.py` | typed `httpx2` client: register, heartbeat, leave, claim, proxy CA, complete, fail, block, ask, progress, accounts, artifacts |
| `runner.py` | Docker lifecycle: run arguments, spec validation, teardown, orphan reaping |
| `proxy_ca.py` | fetches the credential proxy CA, stores it 0644, and builds the read-only mount |
| `harness_probe.py`, `muse_shell_probe.py` | before registration: which of the Agy and Muse harnesses the agent image can run ([spec](../../docs/specs/native-worker.spec.md) 3.14) |
| `attempt_dirs.py` | an attempt's scratch and cache directories, launch records, quarantine |
| `loop.py`, `hooks.py`, `delivery.py` | the claim loop: attempt fencing, pause and resume, failover, per-attempt hooks, delivery contract |
| `supervisor.py` | `argus-worker supervisor`: runs and scales the workers of a host ([spec](../../docs/specs/host-worker-supervisor.spec.md)) |
| `workspace/` | task checkout, checkpoint, recovery, inputs, retention |
| `relays/` | live log, changes, usage, milestones, attachments, git bridge, stderr tail |
| `integrations/` | MCP broker and Kubernetes route |
| `sessions/base.py` | the `Session` protocol and `ScriptedSession`, a deterministic fake |
| `sessions/claude.py`, `codex.py`, `bridge.py`, `cursor.py`, `agy.py`, `muse.py`, `paired.py` | engine adapters, Credential Proxy wiring (`wiring.py`), recorded-transcript failure/usage parsers (`failures.py`, `usage.py`), and opt-in `dsh` executor |

## Install

```bash
uv tool install ./apps/worker   # puts `argus-worker` on PATH
argus worker setup              # runs it; see the runbook
```

Steps and the local agent image build:
[native worker runbook](../../docs/runbooks/2026-12-09.native-worker-phase4.ref.md).

## Configuration

| Variable | Meaning |
| --- | --- |
| `ARGUS_URL`, `ARGUS_BOOTSTRAP_TOKEN` | API address and the one-time registration token |
| `ARGUS_WORKSPACES_ROOT`, `ARGUS_AGENT_IMAGE` | required; `WorkerOptions` of the pool |
| `ARGUS_WORKER_NAME`, `ARGUS_NODE_ID`, `ARGUS_WORKER_INSTANCE` | identity; the instance id labels the containers |
| `ARGUS_KEEP_ALIVE` | `0`: leave after one task |
| `ARGUS_PROXY_CA_DIR` | worker-owned host directory for the proxy CA copy (default `~/.local/state/argus-worker/<instance>`) |
| `ARGUS_WORKER_CPUS`, `_MEMORY`, `_PIDS` | container limits (2, 4g, 512). Checked at startup: CPUs above 0, memory as Docker spells it (`4g`, `1.5g`, bytes; at least 6m), PIDs above 0 (`-1`, unlimited, is refused) |
| `ARGUS_WORKER_TMPFS_SIZE` | size of the container's memory-backed `/tmp` (512m); counts against the memory limit |
| `ARGUS_WORKER_SCRATCH_DIR` | private host directory for each attempt's disk-backed `TMPDIR` and package caches (default `~/.argus-worker-scratch`, or inside `ARGUS_DEP_CACHE_DIR` when that is set); also holds the dependencies prepared for a project's declared ecosystems; `off`: keep them in `/tmp` and prepare none |
| `ARGUS_WORKER_SCRATCH_SIZE` | limit of one attempt's scratch (10g); over it the task is blocked as `worker_env` |
| `ARGUS_WORKER_SECCOMP`, `_APPARMOR`, `_CODEX_BWRAP` | profiles from `packages/worker-tools/security/` and the Codex bwrap hook |

## Container rules

Read-only root filesystem, tmpfs for `/tmp` and `/run`, one private disk-backed scratch at
`/tmp/argus-scratch` ([spec](../../docs/specs/dependency-cache.spec.md) 3.9), all capabilities dropped,
`no-new-privileges`, CPU, memory and PID limits, and the `argus.worker.instance`
label. The Docker socket is never mounted. A spec is refused before Docker runs when
it mounts a socket, carries `ARGUS_AGENT_TOKEN`, a credential-shaped variable, or a
value the host holds as a secret.

## Credentials

The claim is always `credential_delivery="proxy"`: the engine and executor leases it
returns carry an opaque token and the agent's CONNECT URL, never a raw credential, and
the worker uses them as delivered (no `/accounts/lease` call at attempt start; the
engine switch after quota or failover still leases, with proxy delivery). A lease for
a proxied provider that is inline or has no proxy delivery is refused before any
container starts; `local` leases hold no secret and are used as delivered. The
container gets `ARGUS_PROXY_TOKEN_<ROLE>` and `ARGUS_PROXY_URL_<ROLE>`; engines that
need the CONNECT proxy (Mode B) and git get `HTTPS_PROXY` from the lease's
`connect_url` per attempt. That URL carries the CONNECT password: it is scanned out
of engine output and never logged.

The worker fetches the proxy's public CA (`GET /api/proxy/ca.pem`) at startup and
before each attempt, writes it atomically with mode 0644 to `ARGUS_PROXY_CA_DIR` and
mounts that one file read-only at `/etc/argus/proxy-ca.pem` in every task container;
`SSL_CERT_FILE`, `NODE_EXTRA_CA_CERTS` and `GIT_SSL_CAINFO` point there, and
`SSL_CERT_DIR=/etc/ssl/certs` keeps the public roots readable for clients (uv) that treat
`SSL_CERT_FILE` as their whole trust store.

If the API answers `409 credential_proxy_disabled` (or `credential_proxy_not_ready`),
a claim logs the reason, names `ARGUS_CREDENTIAL_PROXY_BIND` and
`argus worker setup --native`, and backs off 60 seconds; the same answer at startup
exits with status 2.

## Mode B engines and Agy 401 recovery

Cursor, Agy, Muse, Claude login leases without a proxy base URL and Codex ChatGPT-login
leases run through the scoped CONNECT proxy: the container holds sentinels only
(`sessions/wiring.py`) and the proxy swaps in the real credential on the allowed hosts
and paths. A Cursor `api_key` lease is wired like a login: the proxy exchanges the key
in the API, and the container never holds it.

When an Agy turn ends with a provider auth rejection (the `UNAUTHENTICATED (code 401)`
notice, `AGY_ERROR` or `proxy_credential_expired`), the worker calls
`POST /api/accounts/{id}/credential/refresh` once with `force: true`, refuses any
response that carries a raw `credential` or lacks proxy delivery, and retries the turn
once. `409 credential_refresh_rejected` fails the attempt as `auth_expired`; a second
401 fails it as `provider_protocol`; `503` backs off and retries within the refresh
limits. The account is never marked `auth_rejected` on a first 401.

## Tests

```bash
uv run pytest apps/worker/tests
ARGUS_DOCKER_TESTS=1 uv run pytest apps/worker/tests/test_runner.py   # real Docker
```

`test_mode_b_e2e.py` runs each Mode B engine's real wiring through the in-process proxy and fake TLS
upstreams; `test_agy_401_recovery.py` covers the Agy 401 path.
`test_harness_routes.py` runs the Agy and Muse chain routes from the startup probe to the provider request.
`test_real_api.py` drives the real API app over ASGI as the system under test.
