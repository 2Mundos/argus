<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/wordmark-dark.svg">
    <img src="assets/wordmark-light.svg" alt="Argus" width="294">
  </picture>
</h1>

<p align="center">
  Control plane for a fleet of AI coding agents. One process, one SQLite file.
</p>

<p align="center">
  <a href="https://github.com/2Mundos/argus/actions/workflows/quality.yaml"><img src="https://github.com/2Mundos/argus/actions/workflows/quality.yaml/badge.svg?branch=main" alt="Quality CI"></a>
  <a href="https://github.com/2Mundos/argus/releases/latest"><img src="https://img.shields.io/github/v/release/2Mundos/argus?sort=semver" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="License: Apache-2.0"></a>
  <a href="https://github.com/orgs/2Mundos/packages/container/package/argus"><img src="https://img.shields.io/badge/image-ghcr.io%2F2mundos%2Fargus-2496ED?logo=docker&logoColor=white" alt="Container image on GHCR"></a>
</p>

**For** teams and solo developers who run several AI coding agents (Claude Code,
Codex, Cursor, Copilot, OpenCode, Antigravity, local models) against their
repositories and want them to share one queue instead of a pile of terminals.

**The problem:** each agent works alone. Nobody knows who is on which task,
work stalls when a subscription's quota runs out, and token spend is invisible
until the bill arrives.

**Why Argus?** It is the one place that hands out work, keeps it moving across
accounts, and shows what it cost, and it deploys as a single container with no
database server, broker or cloud service to run next to it.

- **Chat with an orchestrator.** Describe the work in Chat; an orchestrator
  agent turns it into tasks, routes them and works the inbox (questions,
  reviews, approvals). It can run inside the Argus process on an API-key account,
  with no container ([built-in orchestrator](docs/specs/builtin-orchestrator.spec.md)).
- **Leased task queue.** Workers claim tasks under a lease and heartbeat it; an
  expired lease puts the task back, and retries, dependencies, blocking and
  steering are built in ([worker lifecycle](docs/specs/worker-lifecycle.spec.md)).
- **Routes per difficulty.** Each difficulty, from trivial to hard, has an
  ordered list of engine and model alternatives, and an independent reviewer
  chain that never picks the author's model ([execution chains](docs/specs/execution-chains.spec.md)).
- **Account failover on quota.** Provider accounts are leased by priority and
  availability; when one hits its quota the task goes back to the queue without
  spending an attempt and runs on the next usable account, or waits until one
  resets ([account selection](docs/specs/account-selection.spec.md)).
- **Delivery you can see.** A task can be held to a merged pull request; Argus
  reads the PR's state, CI checks and review from GitHub or Gitea and shows them
  on the task ([task delivery](docs/specs/task-delivery.spec.md)).
- **Projects, routines and knowledge.** Each project has its repository, task
  defaults, board and dependency graph; routines create tasks on a cron schedule;
  a shared wiki reaches every worker with its claim ([routines](docs/specs/routines.spec.md),
  [knowledge](docs/specs/knowledge.spec.md)).
- **MCP for your agents.** Claude Code, Codex and other MCP clients connect to
  `/mcp` to claim, report and complete tasks ([MCP](#connecting-agents-mcp)).
- **Cost and usage dashboard.** Tokens and estimated spend per project,
  account and day, next to fleet health and live work ([cost view](docs/specs/cost-view.spec.md)).
- **Worker pools anywhere.** Argus starts worker containers on local or remote
  Docker hosts or Kubernetes, on request from the orchestrator or a user.

**Lightweight and single-node first.** Argus is one process with one SQLite
database (continuously backed up by Litestream) and no required external
services: `docker run -v argus-data:/data ghcr.io/2mundos/argus:latest` is a full deployment. The fleet
it manages can live on remote Docker hosts or Kubernetes; Argus itself stays on
one node. See [`docs/specs/single-node.spec.md`](docs/specs/single-node.spec.md).

![Argus dashboard: task, agent, pool, inbox and account summaries, and the live workers sidebar](assets/screenshots/dashboard.png)

<details>
<summary>More screenshots: Tasks, Task detail, Routines, Fleet, Cost</summary>

**Tasks**: a project's board, from waiting to done, with each task's model and attempt.
![Tasks: a project's task board by state](assets/screenshots/tasks.png)

**Task detail**: the pull request, its CI checks and merge gate, and the execution route.
![Task detail: pull request, checks and execution route](assets/screenshots/task-detail.png)

**Routines**: recurring work on a cron schedule; each run is an ordinary task.
![Routines: schedules, next and last runs](assets/screenshots/routines.png)

**Fleet**: pool health, tasks by state, queue and run times.
![Fleet: pool health and tasks by state](assets/screenshots/fleet.png)

**Cost**: tokens and estimated spend per day, with how much of it was measured.
![Cost: token usage and estimated spend by day](assets/screenshots/cost.png)

</details>

## Quickstart

Needs curl (Linux, macOS, or Windows with WSL 2); running Argus itself
needs Docker. Watching a remote Argus needs no Docker and no local install:
install the launcher, then `argus tray --url https://host` (plus `uv` for the tray).

```bash
curl -fsSL https://github.com/2Mundos/argus/releases/latest/download/install.sh | sh
argus up   # asks whether to set up workers, then prints the dashboard URL and admin token
```

Workers run the coding agents in Docker on this machine. Saying yes gives
Argus the Docker socket (root-equivalent on that host) and pulls about 7 GB.
`argus up --workers` or `--no-workers` answers without asking; later,
`argus worker setup` or `argus worker remove` changes it.

This installs the newest [release](https://github.com/2Mundos/argus/releases).
To pin one instead, set `ARGUS_VERSION=vX.Y.Z` for the installer and pass
`--version vX.Y.Z` to the first `argus up`; later, `argus update vX.Y.Z`
moves to a chosen release.

To upgrade, run `argus update`. It shows the release notes, backs up the
database, upgrades, and rolls back if the new version does not start.
`argus status`, `argus backup`, `argus restore <name>`, `argus logs` and
`argus down` cover the rest ([launcher](docs/specs/launcher.spec.md)). Settings
live in `~/.config/argus/`; keep a copy of `age-key.txt` there, since it decrypts
provider credentials. `argus uninstall` removes everything the launcher
created after listing it; `--keep-data` keeps the data for a later install.

For a desktop tray on Linux, macOS or Windows, install
[`uv`](https://docs.astral.sh/uv/getting-started/installation/). `argus up`
automatically starts the tray in the background when a desktop is available.
Use `argus up --no-tray` to skip it; headless installs skip it automatically.
The menu offers Open Argus, Up, Down, Restart, Backup and recent logs, with health,
task and agent counts, inbox size and uptime.
Qt downloads once into uv's cache. On GNOME, enable the AppIndicator extension
if the desktop has no tray. Stats use the generated token automatically;
Sign in for stats accepts an existing token for the current tray session.
Quit Tray leaves Argus running; Down keeps the tray available to start it again.
`argus tray` can also start it manually. `argus tray --url https://host`
monitors a remote Argus instead (`ARGUS_ADMIN_TOKEN` seeds stats for the
session, else Sign in for stats). Startup errors are recorded in
`~/.config/argus/tray.log` ([desktop tray](docs/specs/tray.spec.md)).

On Windows, run the install line and `argus up` inside WSL 2 with Docker
available. Install `uv` on **Windows**, then reopen the WSL terminal and run
`argus up` there. It automatically launches a native Windows tray; Open Argus
uses the Windows browser. Its controls run the launcher in the original WSL
distribution as the same user. WSL localhost forwarding must be enabled for
health and stats.

The manual route (plain `docker run`, Compose, building from source) is under
[Run with Docker](#run-with-docker).

## Layout

- `apps/api/` — FastAPI control-plane API (Python, `argus_api`).
- `apps/dashboard/` — Operator dashboard (Vite + React + TypeScript), served by
  the API process in production.
- `packages/core/` — Shared domain types (Python, `argus_core`).
- `packages/api-client/` — TypeScript API client generated from the OpenAPI
  schema (`make openapi`).
- `skills/` — Agent skills, such as `argus-orchestrator` for running a fleet over MCP.
- `evals/` — Model-facing evals for the orchestrator tools and worker protocol.
- `scripts/` — Repository checks (specs, paths, language), release and dev helpers.
- `docs/` — Specs and drafts. Spec first: nothing is built before it is written
  down in `docs/specs/` (see [`docs/README.md`](docs/README.md)).
- `apps/worker/` — Host-native worker (`argus-worker`) that runs coding agents in
  ephemeral Docker containers behind the Credential Proxy.
- `packages/worker-tools/` — In-container helper CLIs, engine wrappers, and sandbox
  profiles shipped inside `argus-worker-agent`.
- `examples/echo-worker/` — Minimal worker speaking the Argus API (reference and
  integration-test image).
- `deploy/` — Dockerfiles and Compose (`compose.yaml`). `.github/` — CI.

## Development

Requires `uv`, [mise](https://mise.jdx.dev) (pins Python, Node, pnpm, uv, gitleaks; `mise install`). Docker only for the `docker` target and image builds.

```bash
make setup        # uv sync + pnpm install
make hooks        # enable the pre-push hook: make check-changed + secret scan
make dev-api      # API under /api on this checkout's own port; state in ./.argus (seeded from the preview DB; DATA_DIR=, NO_SEED=1)
make dev-dashboard # this checkout's dashboard port, proxies /api to its dev-api; both print one `dev:` line
make seed-dev     # re-seed ./.argus from a pruned copy of the preview DB (ACCOUNTS=1 adds accounts)
make check        # lint + typecheck + test (what CI runs)
make check-changed # only what changed since origin/main's merge base can affect (full check if unknown)
```

### Replay worker (dev only)

Watch a task flow through a local Argus with no model: `argus-replay` claims the
next task that requires the `replay` capability and plays a recorded attempt back
through the MCP tools a worker uses. Off unless `ARGUS_DEV_REPLAY=1`.

```bash
curl -s -X POST localhost:8000/api/tasks -H "Authorization: Bearer $ARGUS_ADMIN_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"project":"<project>","title":"replay me","required_capabilities":["replay"]}'
ARGUS_DEV_REPLAY=1 ARGUS_ADMIN_TOKEN=... uv run argus-replay \
  --fixture apps/api/tests/fixtures/replay/sample-attempt.json --speed 4
```

Steers and cancels sent during playback are honoured. A fixture holds the event
stream only (log lines, progress, model reports, final output); the workspace diff
is not recorded, so task changes and delivery are not replayed. Point it at a dev
instance: an untagged task matches every worker, and the command refuses it.
Record a fixture from a **copy** of a database, then review it before committing:
`ARGUS_DB=copy.db scripts/record_attempt.py <task_id> <attempt> -o fixture.json`
(secrets and absolute paths are redacted; times are offsets from the first step).

## Run with Docker

The [Quickstart](#quickstart) launcher does all of this for you; this section is
the manual equivalent. One process, one volume ([single-node](docs/specs/single-node.spec.md)): the
same port serves the dashboard at `/` and the API under `/api`. Every release
publishes the image to `ghcr.io/2mundos/argus:vX.Y.Z` and moves `latest` to the
newest one (versions are on the [releases
page](https://github.com/2Mundos/argus/releases), see
[releases](docs/specs/releases.spec.md)). `latest` is fine for trying Argus; a
deployment pins a version and upgrades on purpose, after reading the release
notes: a release with a migration cannot be rolled back by switching images.
To pin, replace `latest` below with a release tag (`vX.Y.Z`).

```bash
docker run --name argus -d -p 127.0.0.1:8000:8000 -v argus-data:/data \
  ghcr.io/2mundos/argus:latest
until docker exec argus test -s /data/admin-token 2>/dev/null; do sleep 1; done   # first start takes a while
docker exec argus cat /data/admin-token   # sign in with this
# Dashboard: http://127.0.0.1:8000
```

`-p` publishes the port on this host only and `-v` keeps the database, the
admin token and artifacts across restarts and upgrades; without them the
dashboard is unreachable and the state is lost with the container.

To build from a clone instead:

```bash
docker compose -f deploy/compose.yaml up --build
docker compose -f deploy/compose.yaml exec argus cat /data/admin-token
```

or without Compose, `docker build -f deploy/Dockerfile.api -t argus .` and the
`docker run` above with `argus` as the image.

Publish on loopback as above: Argus serves plain HTTP and ships no reverse
proxy, so TLS must terminate at a proxy you run in front of it before exposing
it beyond this host. Exposure is the `-p` / Compose `ports` address.

- Preset the admin token with `-e ARGUS_ADMIN_TOKEN=<32+ chars>` (otherwise
  first start writes `/data/admin-token`, never logged).
- Provider accounts: mount an age key so Argus can read/write its SOPS file:
  `-v ./age-key.txt:/keys/age.txt:ro -e SOPS_AGE_KEY_FILE=/keys/age.txt`
  `-e SOPS_AGE_RECIPIENTS=age1…` (`age-keygen -o age-key.txt`).
- Workers: `-e ARGUS_PUBLIC_URL=<url>` is the address workers use to call this
  Argus. Until it is set, Argus starts no worker and Workers › Agents says
  so; the dashboard and API work without it. Local Docker pools use
  `http://host.docker.internal:8000` (the Compose files set it, see below);
  remote hosts and Kubernetes use the URL of the TLS proxy in front of Argus.
- Local Docker pools on Linux: merge the overlay to mount the socket and publish
  the API on Docker's bridge gateway, where workers reach it through
  `host.docker.internal`. The dashboard remains available on loopback:

  ```bash
  DOCKER_GID=$(stat -c %g /var/run/docker.sock) \
    DOCKER_BRIDGE_IP=$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}') \
    docker compose -f deploy/compose.yaml -f deploy/compose.docker.yaml up --build
  ```

- Continuous backup: `-e LITESTREAM_REPLICA_URL=s3://bucket/argus` (plus
  `LITESTREAM_ACCESS_KEY_ID` / `LITESTREAM_SECRET_ACCESS_KEY`).

CI builds and boots the control-plane image, and builds the `argus-worker-agent` and
echo-worker images, on every `main` push and when their inputs change on a PR
(`.github/workflows/quality.yaml`).

## Operating it

| Endpoint | Auth | Use |
| --- | --- | --- |
| `GET /healthz` | none | liveness: the process is up |
| `GET /readyz` | none | readiness: `503` when the database is unreadable or the writer is held over 5 s, a loop stalled, or the disk is full (`degraded` is still `200`); never takes the writer, result cached ~2 s |
| `GET /api/metrics` | admin token | Prometheus text: tasks, agents, pools, accounts, queue age, loop health, DB and disk size |
| `GET /api/system` | any token | the same facts as JSON, shown under Dashboard › System |

```yaml
# prometheus.yml
scrape_configs:
  - job_name: argus
    metrics_path: /api/metrics
    authorization: { credentials: argus_admin_… }   # an admin token labeled "prometheus"
    static_configs: [{ targets: ["argus:8000"] }]
```

A good first alert is `argus_task_oldest_ready_age_seconds` growing while
`argus_agents{state="active"}` is 0, or `argus_pool_status{status!="ok"} == 1`.

## Workers on Kubernetes

A pool with `target: kubernetes` runs each instance as a Pod. Give it an explicit
kubeconfig context (or `in-cluster`) and a namespace; Argus never uses the
kubeconfig's current context.

```bash
kubectl create namespace workers
kubectl apply -n workers -f deploy/kubernetes/rbac.yaml   # least-privilege Role
curl -X PUT $ARGUS/api/pools/kw -H "Authorization: Bearer $ADMIN" \
  -H 'Content-Type: application/json' -d '{
  "target": "kubernetes", "image": "registry.example/worker:1",
  "desired_replicas": 2, "max_replicas": 5,
  "kubernetes": {"context": "my-cluster", "namespace": "workers"}
}'
```

Pods must be able to reach `ARGUS_PUBLIC_URL`. Try it on a throwaway cluster with
`make test-k8s` (kind; see the target's comment).

## Connecting agents (MCP)

Argus serves an MCP endpoint at `/mcp`. Register an agent (mint a bootstrap
token in the dashboard under Workers › Agents, then `POST /api/agents/register`) and give the MCP client
its token, for example with Claude Code:

```bash
claude mcp add --transport http argus http://localhost:8000/mcp \
  --header "Authorization: Bearer argus_agent_…"
```

The tools cover the whole loop: `claim_task`, `heartbeat`, `report_progress`,
`complete_task`, `ask_question`, knowledge search and writes, and account leasing
with quota fallback.


## Contributing

See [`CONTRIBUTING.md`](CONTRIBUTING.md) and the [Code of Conduct](CODE_OF_CONDUCT.md).
Report vulnerabilities privately ([`SECURITY.md`](SECURITY.md)).

## License

Apache License 2.0. See [`LICENSE`](LICENSE).
