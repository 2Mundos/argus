# argus-worker

Host-native Argus worker supervisor ([native worker spec](../../docs/specs/native-worker.spec.md),
phases 3b–3c). It registers with Argus, claims one task at a time, runs the task agent
in a locked-down Docker container and reports the outcome over the existing REST
API. It imports nothing from `argus_api`; the wire models come from `argus-core`.

Workspaces, checkpoints, relays and delivery (3d), and the launcher, dashboard
and engines catalog (3e) are not part of this phase.

## Modules

| Module | Role |
| --- | --- |
| `cli.py`, `config.py` | `argus-worker` entrypoint, environment settings, SIGTERM/SIGINT stop, SIGUSR1 drain |
| `api_client.py` | typed `httpx2` client: register, heartbeat, leave, claim, complete, fail, block, ask, progress, accounts, artifacts |
| `runner.py` | Docker lifecycle: run arguments, spec validation, teardown, orphan reaping |
| `loop.py` | the supervisor: attempt fencing, pause and resume, failover hooks |
| `sessions/base.py` | the `Session` protocol and `ScriptedSession`, a deterministic fake |
| `sessions/claude.py`, `codex.py`, `bridge.py`, `cursor.py`, `agy.py`, `muse.py`, `paired.py` | engine adapters, Credential Proxy wiring (`wiring.py`), recorded-transcript failure/usage parsers (`failures.py`, `usage.py`), and opt-in `dsh` executor |

## Configuration

| Variable | Meaning |
| --- | --- |
| `ARGUS_URL`, `ARGUS_BOOTSTRAP_TOKEN` | API address and the one-time registration token |
| `ARGUS_WORKSPACES_ROOT`, `ARGUS_AGENT_IMAGE` | required; `WorkerOptions` of the pool |
| `ARGUS_WORKER_NAME`, `ARGUS_NODE_ID`, `ARGUS_WORKER_INSTANCE` | identity; the instance id labels the containers |
| `ARGUS_KEEP_ALIVE` | `0`: leave after one task |
| `ARGUS_WORKER_CPUS`, `_MEMORY`, `_PIDS` | container limits (2, 4g, 512) |
| `ARGUS_WORKER_SECCOMP`, `_APPARMOR`, `_CODEX_BWRAP` | profiles from `packages/worker-tools/security/` and the Codex bwrap hook |

## Container rules

Read-only root filesystem, tmpfs for `/tmp` and `/run`, all capabilities dropped,
`no-new-privileges`, CPU, memory and PID limits, and the `argus.worker.instance`
label. The Docker socket is never mounted. A spec is refused before Docker runs when
it mounts a socket, carries `ARGUS_AGENT_TOKEN`, a credential-shaped variable, or a
value the host holds as a secret.

## Credentials

Leases are requested with `credential_delivery="proxy"`: the container gets only the
opaque `ARGUS_PROXY_TOKEN_<ROLE>` and `ARGUS_PROXY_URL_<ROLE>`. A credential the claim
carried inline is replaced by a proxy lease and dropped. If the API answers
`409 credential_proxy_disabled`, the attempt fails with that code and no container
starts.

## Tests

```bash
uv run pytest apps/worker/tests
ARGUS_DOCKER_TESTS=1 uv run pytest apps/worker/tests/test_runner.py   # real Docker
```

`test_real_api.py` drives the real API app over ASGI as the system under test.
