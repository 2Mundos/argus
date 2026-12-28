# Argus — Documentation Index

Everything the team writes down lives here, versioned next to the code it
describes. **Every document under `docs/` must be linked from this page**; CI
fails otherwise (`scripts/validate_docs.py`).

## Conventions

- `docs/specs/topic.spec.md` — **living** documentation, no date. Describes
  current intended behaviour and is updated in the same PR that changes it.
  Follows [`templates/spec.md`](templates/spec.md) and opens with `status`,
  `created` and `updated` frontmatter; [the specs index](specs/README.md) lists
  every spec's status (`scripts/check_specs.py`).
- Everything else is a **point-in-time** record named
  `YYYY-MM-DD.name.type.md` with `type` in `draft`, `research`, `ref`.

| Directory | Holds |
| --- | --- |
| [`specs/`](specs) | Finalized, living specifications |
| [`drafts/`](drafts) | Work in progress, not yet a spec |
| [`research/`](research) | Investigations and comparisons |
| [`runbooks/`](runbooks) | Operational procedures |
| [`reports/`](reports) | Point-in-time review and QA receipts |
| [`postmortems/`](postmortems) | Systematic bug retrospectives and guardrails |
| [`releases/`](releases) | Release notes, one per version |

## Core principle

Argus starts **lightweight and single-node**: one process, one SQLite database
(replicated by Litestream), no required external services. Read
[the single-node spec](specs/single-node.spec.md) first; every other spec and
every new dependency is judged against it.

## Where to start

The [index](#index) below is the complete catalog. Pick the path that matches
why you are here.

**Operators** (running and operating a node)

- [Local workers](specs/local-workers.spec.md) and [launcher](specs/launcher.spec.md)
- [Operations](specs/operations.spec.md)
- [Runbooks](runbooks/)
- [Onboarding](specs/onboarding.spec.md)

**Contributors** (changing the code)

- [AGENTS.md](../AGENTS.md): repository rules and commands
- [Spec template](templates/spec.md), [specs index](specs/README.md) and [drafts index](drafts/README.md)
- [Single-node spec](specs/single-node.spec.md)

**Architecture and spec readers**

- [Single-node spec](specs/single-node.spec.md)
- [Worker lifecycle](specs/worker-lifecycle.spec.md)
- [Task delivery](specs/task-delivery.spec.md)
- [Specs index](specs/README.md)

## Index

- [Spec template](templates/spec.md)
- [Postmortem template](templates/postmortem.md)

### Specs

- [Specs index](specs/README.md) — every spec with its status
  (`implemented`, `partial`, `draft`, `deferred`, `superseded`)
- [Dashboard live data performance](specs/dashboard-performance.spec.md) — scoped refreshes, task deltas and card rendering

- [Lightweight single-node](specs/single-node.spec.md) — the core principle:
  one process, SQLite + Litestream, no required services
- [Worker lifecycle and task coordination](specs/worker-lifecycle.spec.md) —
  tasks, leases, agents, provisioning, accounts, decisions, outputs
- [Operations](specs/operations.spec.md) — health, readiness, Prometheus metrics,
  and the System widgets
- [Structured logging and request correlation](specs/logging.spec.md) — partial:
  stdlib-only `text`/`json` logging, `contextvars` correlation, `X-Request-ID`,
  proxy/DB/claim diagnostics, and worker attempt spans
- [Worker launch and node capabilities](specs/worker-launch.spec.md) —
  request a worker from the dashboard or MCP; Argus reports what the node can run
- [Native worker runtime and NanoClaw retirement](specs/native-worker.spec.md) —
  host-native Python 3.12 worker (`apps/worker/`) replacing NanoClaw and OneCLI
- [Host worker supervisor and multi-worker scaling](specs/host-worker-supervisor.spec.md) —
  host-side `argus-worker supervisor`, host-managed `worker` pool instances,
  `argus worker scale` / `logs`, and dashboard/MCP scaling
- [Credential proxy (replacing OneCLI)](specs/credential-proxy.spec.md) — draft
  design for the lease-scoped credential proxy replacing OneCLI 1.42 and PostgreSQL
- [Project runtime images](specs/project-runtime.spec.md) — per-project agent
  images, build cache, probes, disposable PostgreSQL/Valkey, and worker contract
- [Execution route implementation handoff](2026-11-17.execution-routes-handoff.ref.md) — preserved prototype assessment and remaining dependency-ordered implementation.
- [Execution chains](specs/execution-chains.spec.md) — partial typed contract and implementation
  decomposition for ordered complete paired/single-layer alternatives per difficulty;
  runtime and Setup are not implemented
- [Engines, executors and the local model](specs/engines.spec.md) —
  who runs the worker loop vs. who gets delegated work; real readiness; local routing
- [Local Strata harness](specs/local-harness.spec.md) — NanoClaw failover to the
  node's Anthropic-compatible model when cloud accounts are unavailable; one
  endpoint per runtime (API vs worker containers), per-account health, and the
  admin editor and test for local accounts
- [Global account selection](specs/account-selection.spec.md) — leases rank every
  usable account by priority and availability; no pool or worker provider lists.
- [Codex accounts](specs/codex-accounts.spec.md) — import or generate a ChatGPT
  login as an Argus account; engine selection and fallback between engines
- [Claude accounts](specs/claude-accounts.spec.md) — import, generate with a
  dedicated login, or renew an Anthropic credential as an Argus account
- [Cursor accounts](specs/cursor-accounts.spec.md) — import a login or API key
  for the delegated Cursor CLI; executor lease and OneCLI path-scoped injection
- [Copilot accounts](specs/copilot-accounts.spec.md) — import a GitHub Copilot token for
  the delegated Copilot CLI; executor lease, sentinel env and OneCLI injection
- [Google (Antigravity) accounts](specs/google-accounts.spec.md) — import a Gemini API
  key or Google OAuth login for the delegated Antigravity CLI (`agy`); executor lease,
  sentinel env/stub and OneCLI injection
- [Muse accounts](specs/muse-accounts.spec.md) — import a Meta API key or muse
  login for the Muse harness and delegated CLI (`muse`); engine and executor leases,
  sentinel env and OneCLI injection
- [Custom accounts](specs/custom-accounts.spec.md) — an OpenAI-compatible endpoint
  (OpenRouter first) as an account: model and routing per role, probe, 402/429 failover
- [Custom harness](specs/custom-harness.spec.md) — NanoClaw Claude Code on a custom
  engine account via a loopback Anthropic→OpenAI bridge; executor stays independent
- [Knowledge](specs/knowledge.spec.md) — projects (repository, Projects page, stats)
  and a versioned wiki shared by agents and people, delivered with every claim
- [Home](specs/home.spec.md) — the default dashboard tab: what needs attention,
  complete totals for every core state, recent activity, and health
- [Command palette](specs/command-palette.spec.md) — Ctrl+K search over pages, projects,
  workers and tasks, and letter shortcuts
- [Dashboard action feedback](specs/dashboard-actions.spec.md) — every control
  that awaits a server mutation disables and shows an in-button spinner
- [Dashboard PWA](specs/dashboard-pwa.spec.md) — installable dashboard: manifest, shell-only service worker, mobile install banner
- [Dashboard working indicator](specs/dashboard-working.spec.md) — the ARGUS wordmark
  gradient rolls while a mutation runs or the orchestrator is answering
- [Dashboard visual design](specs/dashboard-visual.spec.md) — colour roles, surfaces, type,
  corners, buttons and focus shared by every page
- [Dashboard navigation](specs/dashboard-navigation.spec.md) — a nine-entry menu, Workers
  and Setup as tab groups, and a bottom tab bar on phones
- [Agent hygiene](specs/agent-hygiene.spec.md) — lost/gone identities by pool and
  heartbeat age, bounded opt-in archiving, and the lost-holding-claims and
  lost-spike alerts
- [Agent resource hygiene](specs/agent-resource-hygiene.spec.md) — session
  containers: harness children get a higher OOM score, and CPU-count defaults
  follow the container's CPU quota
- [Failure classes](specs/failure-classes.spec.md) — one class per failure reason
  picks the retry (block, backoff, requeue, hand to a human), and a channel
  preflight blocks environment problems before any model work
- [Fleet health](specs/fleet-health.spec.md) — the Fleet tab: pool liveness, queue
  and run time, success rate, failures by reason, with `no data` when unknown
  Screenshot: [2026-10-20.fleet-health.screenshot.png](evidence/2026-10-20.fleet-health.screenshot.png)
- [OneCLI cleanup](specs/onecli-cleanup.spec.md) — *(superseded by [credential proxy](specs/credential-proxy.spec.md))* former deletion loop for OneCLI entries of terminated NanoClaw instances
- [Workspace cleanup](specs/workspace-cleanup.spec.md) — opt-in, dry-run-first
  deletion of terminated NanoClaw instance directories after their unpublished git
  work is archived and verified
- [Storage usage](specs/storage-usage.spec.md) — read-only, bounded disk usage
  by worker, task and cache family, with capacity and reclaim estimates
- [Dependency download cache](specs/dependency-cache.spec.md) — opt-in,
  trust-scoped, lockfile-gated reuse of package downloads across native worker
  attempts, served as private copies
- [Disk pressure](specs/disk-pressure.spec.md) — opt-in, bounded reclamation on
  native workers under low disk, through the dependency cache and the workspace TTL
- [Project code availability](specs/project-code-availability.spec.md) — every
  task on a project with a configured repository gets a checkout before the
  model; push and forge mutation stay on `repository:write`
- [Task workspace](specs/task-workspace.spec.md) — a stable git workspace per
  such task, keyed by task id, created and checked before the model, blocking
  with a typed `env_workspace_*` reason
- [Task checkpoint](specs/task-checkpoint.spec.md) — hash-verified, node-local
  preservation of a task's unpublished work and its restore by the next attempt,
  or a typed `env_checkpoint_*` block
- [Task workspace recovery](specs/task-workspace-recovery.spec.md) — bounded
  node-local preserve and restore of a task workspace across NanoClaw instances
- [Task finalization](specs/task-finalization.spec.md) — which step an attempt is in
  (executing, checkpoint follow-up, unknown), fenced worker report, no implied
  preservation
- [Live work](specs/live-work.spec.md) — what an agent is doing now: task activity
  feed, agent drawer with its current work and container output, and a fixed
  live status bar (expandable recent-event feed)
- [Gitea helper for workers](specs/gitea-helper.spec.md) — `argus-gitea-api`
  command matrix, exit codes, security model, and the review-findings gate
- [GitHub repositories](specs/github-repositories.spec.md) — github.com forge
  credentials, OneCLI injection for github.com, and `argus-github-api`
- [Progress milestones](specs/progress-milestones.spec.md) — structured progress
  signals (commit, PR, CI, gate) on task cards and a no-signal indicator
- [Task helpers](specs/task-helpers.spec.md) — `argus-task`: token-free waits on CI
  and reviews that a steer interrupts, PR readiness, CI failure digest, and one-call
  delivery; a `waiting` milestone; `attach` stores a worker's report or delegate
  output as a task artifact
- [Stall visibility](specs/stall-visibility.spec.md) — fail a vanished session
  (`session_lost`), flag quiet claimed tasks in the inbox and worker rail, and
  explain late lease/agent expiry and the likely stall cause
- [Task live log](specs/task-live-log.spec.md) — a redacted ring of an attempt's
  output, streamed as `task.log`; the Live panel and MCP `get_task_log`
- [Task changes](specs/task-changes.spec.md) — a bounded, redacted diff of the task
  workspace, computed in the container and shown in a Changes panel beside Live
- [Task cost and budget](specs/task-cost.spec.md) — estimated spend per task and
  attempt, live; an optional `budget_usd` steers the attempt to wrap up and blocks new attempts
- [Questions from a native worker](specs/worker-questions.spec.md) — partly built: how an agent
  asks for a decision or for help, and waits for the answer in the same session.
- [Task steering](specs/task-steering.spec.md) — a manager sends a message to the
  attempt in flight; delivered on heartbeat, injected into the NanoClaw session as a
  framed operator instruction; expires with the attempt, or ends `unknown` when it
  was dispatched and never acknowledged
- [Quota resume](specs/quota-resume.spec.md) — a quota pause keeps the Claude session
  id; the next claim on the same node and engine sends one framed message or falls
  back to a fresh session; resume (opt-in, `ARGUS_QUOTA_RESUME=1`) seeds the new
  session's runner continuation; real two-account run not done
- [Session continuity](specs/session-continuity.spec.md) — `ask` and `quota`
  pauses hold the claimed attempt and session in place; a new attempt starts only
  when the process ends or is replaced; resume stays opt-in
  (`ARGUS_QUOTA_RESUME`) and real-provider verification is not done
- [Single-layer experiment](specs/single-layer-experiment.spec.md) — superseded P7 A/B;
  its host arm and assignment tool are removed, replaced by single-layer routes in
  [execution chains](specs/execution-chains.spec.md); no result exists
- [Account usage](specs/account-usage.spec.md) — tokens spent and quota left per
  provider account: reported usage, Codex quota probe, Cursor pools, charts
- [Cost view](specs/cost-view.spec.md) — the Cost tab: tokens and estimated cost
  per project and account over 24h/7d/30d, price table, unpriced models
- [Model observability](specs/model-observability.spec.md) — which model ran in the
  harness and delegate layers, with evidence, and the routing/fallback timeline
- [Model-facing evals](specs/model-facing-evals.spec.md) — `evals/`: real models
  run against the real MCP tool text, persona and worker prompt, scored on a
  fake world; cases from real failures, controls, baselines; not in CI
- [MCP operations](specs/mcp-operations.spec.md) — inbox and fleet journeys over
  MCP with compact, paged responses; REST/MCP coverage audit
- [Task inputs](specs/task-inputs.spec.md) — byte-exact upload of shared
  attachments, the inputs view and receipts, materialization by the NanoClaw
  channel, required inputs and `env_input_*` blocks
- [Task resumability preflight](specs/task-resumability-preflight.spec.md) —
  read-only assessment of task/attempt/lease state, WIP and attachment
  availability before answer/requeue/release; metadata and receipts are not
  current proof
- [Worker read scope](specs/worker-read-scope.spec.md) — workers may only read
  tasks/artifacts they have leased and knowledge/events for those projects;
  orchestrators and admins stay global
- [Task archive](specs/task-archive.spec.md) — archive terminal tasks out of lists
  and totals; reversible, never deletes
- [Task graph](specs/task-graph.spec.md) — a project's tasks and
  dependencies drawn as a left-to-right graph.
- [Task dependencies](specs/task-dependencies.spec.md) — edit a waiting task's
  dependencies with a cycle check; stuck dependents surface in the inbox
- [Task edit](specs/task-edit.spec.md) — edit a task's title, spec, criteria, priority,
  capabilities, pins and dependencies with one rule set for REST, MCP and the dashboard;
  re-route a blocked task
- [Task defaults](specs/task-defaults.spec.md) — global and per-project defaults for
  the fields a new task leaves out, with their source recorded at creation
- [Task drafts](specs/task-drafts.spec.md) — persisted, never-claimable task drafts
  published in one validated, idempotent transaction (atomic or partial)
- [Command guard](specs/command-guard.spec.md) — a `PreToolUse` hook that blocks a
  short list of catastrophic shell commands; accident prevention, not a sandbox
- [Codex hook trust](specs/codex-hook-trust.spec.md) — no hook-trust bypass in the
  native Codex provider; the guard and memory hooks are trusted before the first
  thread, or the query is refused
- [Pool editor](specs/pool-editor.spec.md) — separate host and NanoClaw agent image fields with verified
  choices, version-checked saves, field-level errors
- [Pool delete](specs/pool-delete.spec.md) — admin DELETE with name confirmation; refuses
  system pools and any still-live instance
- [Login clients](specs/login-clients.spec.md) — the pinned Claude and Codex
  clients are downloaded on first sign-in into the data volume, checksum-verified
- [Local workers](specs/local-workers.spec.md) — `argus worker setup`: published
  NanoClaw host and agent images, the OneCLI gateway, a ready worker template
- [Launcher](specs/launcher.spec.md) — `argus`: one-line install, `argus up`, and
  `argus update` with a backup first and automatic rollback
- [Desktop tray](specs/tray.spec.md) — automatic with `argus up`, with service controls,
  dashboard access, health and basic statistics on Linux, macOS and Windows/WSL 2
- [Releases](specs/releases.spec.md) — `make release` (or `make release-auto`
  for prepare, wait, merge, pull and tag in one), version inference, notes
  that say whether an upgrade can be rolled back, the tagged image
- [Task delivery](specs/task-delivery.spec.md) — read-only PR projection (state,
  exact-head checks/statuses, mergeability, review evidence; checklist and
  authorization separate) on REST, MCP and the dashboard; a merge is flagged for
  review, never accepted; green does not authorize merge; a merge elsewhere
  closes the worker's obsolete merge question and resumes it to close with evidence.
- [Task deliverable](specs/task-deliverable.spec.md) — what a task must leave behind; includes the runbook for reconciling a failed task whose PR merged (3.8) and the review disposition and accepted deviation (3.10)
  (response, knowledge, artifact, subtasks, branch, PR open, green or merged),
  validated at creation against capabilities and repository, at completion against
  evidence, and at accept against the forge.
- [Task delivery process](specs/task-delivery-process.spec.md) — persisted
  per-task projection: effective policy with source and revision per field (one
  task > project > global > default resolver), required and skipped steps with
  reasons, evidence that fails closed and goes stale when the head moves, and a
  typed next action.
- [Task discovery and prerequisite evidence](specs/task-discovery.spec.md) —
  bounded task text search with citations, and a read-only view of whether
  dependencies are forge-merged or artifact-verified (distinct from `succeeded`)
- [Task continuation](specs/task-continuation.spec.md) — one typed contract per task:
  phase, artifacts with provenance, checklist evidence, effective decisions, gaps;
  contract first, narrative as history
- [Prompt-data isolation](specs/prompt-data-isolation.spec.md) — task spec,
  acceptance, and knowledge bodies as length-framed untrusted DATA; immutable
  `prompt_trust`; worker child tasks await approval
- [Codex worker sandbox profile (candidate)](specs/codex-sandbox-profile.spec.md) —
  default-on AppArmor/seccomp candidates so Codex's Bubblewrap can run in a
  worker (`off` escape hatch); [provenance](../packages/worker-tools/security/PROVENANCE.md)
  and [runbook](../packages/worker-tools/security/RUNBOOK.md)
- [Browser-helper validation assets](specs/browser-helper-validation.spec.md) —
  opt-in check of a sandbox-ON Chromium in a hardened container with a candidate
  seccomp profile; validation only, no approval, no runtime wiring
- [Security hardening (2026-10-20 medium/low)](specs/security-hardening.spec.md) —
  response headers and CSP, docs off by default, sessionStorage tokens, pod and
  container hardening, OneCLI URL rules, task/artifact caps, agent token expiry;
  reporting a vulnerability: [SECURITY.md](../SECURITY.md)

- [Settings](specs/settings.spec.md) — typed global settings with per-project
  overrides; model preferences move there; optional review by a different model
  before a code task succeeds
- [Instance export and import](specs/instance-export.spec.md) — admin zip export
  and import to move config, history and optional bytes to a fresh instance
- [Pre-merge independent review workflow](specs/pre-merge-independent-review.spec.md) —
  non-circular pre-merge independent review gate bound to exact PR identity and full
  head SHA, reviewer selection and voiding, merge authorization, settle and merge
  continuation as built, reviewer fixes, and dashboard review rounds
- [PR steward](specs/pr-steward.spec.md) — an approved PR that fails CI,
  conflicts or closes gets a bounded repair attempt or a decision, and every
  automated push leaves an undo note on the PR
- [Merge queue](specs/merge-queue.spec.md) — partly built: verify each PR merged with the
  current base in a clean container, compare with the forge's CI in shadow mode, and
  only then land the tested tree
- [Review policy](specs/review-policy.spec.md) — draft: review tiers (`skip`,
  `standard`, `human`) by changed path, observed before enforced, with a review report
- [Review finding verification](specs/review-finding-verification.spec.md) — implemented:
  structured findings, implementer disputes, repeats, and a verifier that starts in
  observe mode
- [Integrations](specs/integrations.spec.md) — the Setup tab for MCP connections and
  Kubernetes clusters, project-scoped and kept out of Settings and Accounts; the
  dashboard and API manage credentials securely; an admin opts a task into Kubernetes
  integrations and its Claude worker gets a per-attempt kubeconfig, other engines fail closed
- [Forge integrations](specs/forge-integrations.spec.md) — Gitea and GitHub tokens
  are a per-project `forge` integration bound to the repository's host, delivered to
  every repository-backed attempt; Accounts are inference-only
- [Goals](specs/goals.spec.md) — draft for project goals with spec-linked criteria,
  visual progress, evidence and bounded automatic continuation
- [Project specs browser](specs/project-specs.spec.md) — browse a project's
  repository Markdown specs, with cached status, and turn one into an active goal
- [Routines](specs/routines.spec.md) — cron-scheduled task templates per project;
  run findings become deduplicated tasks, approval-gated by default
- [Internal orchestrator](specs/internal-orchestrator.spec.md) — Argus hosts its own
  orchestrator as a system pool; chat with it (including file attachments) is the
  main page; spend cap; skill improvements
- [Built-in orchestrator runtime](specs/builtin-orchestrator.spec.md) — the internal
  orchestrator as an in-process loop on an API-key, custom or local account: no Docker,
  image or OneCLI; same REST/MCP contract, per-step spend, task update notices, local
  model detection
- [Changed-only checks](specs/changed-only-checks.spec.md) — the pre-push hook runs
  only the checks the changed files can affect
- [Path and type gate](specs/path-gate.spec.md) — rejects stray or misplaced new files
  (root allowlist, deny patterns, type by directory, doc names, size) in pre-push,
  `argus-task deliver` and CI
- [Language validation](specs/language-validation.spec.md) — English-only gate for
  new docs, code comments and commit messages (CI job, git hooks and `make language-lint`)
- [Test hygiene checks](specs/test-hygiene.spec.md) — `check_tests.py --strict`
  rejects sleeps, polling, wall-clock asserts, retries and unreasoned skips or suppressions
- [Worktree dev isolation](specs/worktree-dev-isolation.spec.md) — state and ports per
  checkout, seeded from a pruned read-only copy of the preview database
- [Onboarding](specs/onboarding.spec.md) — a wizard from a fresh install to an account,
  a first worker and optionally the internal orchestrator; Home becomes Dashboard

### Drafts

- [Drafts index](drafts/README.md) — every draft with its status; promoted
  drafts are `superseded` and link their spec
- [Task operations and reliability](drafts/2026-10-29.task-operations.draft.md) — the
  unbuilt part: workspace ownership, checkpoint representations and engine events
- [Worker efficiency](drafts/2026-10-24.worker-efficiency.draft.md) — why tasks are
  interrupted and tokens wasted (baseline numbers, root causes), and eight ordered
  proposals: claim reserves the account, owned workspace, one task per session,
  resumable attempts, progress-based liveness, failure classes, single-layer run;
  P1, P3, P6 and P8 shipped, P2/P5 partly (P5 recovery latency now readable on Fleet)
- [Quota resume research](research/2026-10-29.quota-resume.research.md) — credential
  swap is a container recreate today; session validity and Codex resume left open;
  spec-update plan folding into P4
- [Quota resume spike](research/2026-11-02.quota-resume-spike.research.md) — a new
  NanoClaw session whose runner continuation is seeded resumes the Claude Code
  session, against a fake API; a seed with a missing transcript loses the first message
- [Harness stderr tail research](research/2026-10-29.harness-stderr-tail.research.md) —
  the NanoClaw hook drops container stderr today (only `docker logs` stdout is kept)
- [Verification boundary](drafts/2026-10-29.verification-boundary.draft.md) — a
  spec subsection stating what was verified, at which level and versions
- [Replay engine](drafts/2026-10-31.replay-engine.draft.md) — a dev-only worker
  that plays back a recorded attempt through the real API, with no model
- [Repeat-call reminder](drafts/2026-11-04.repeat-call-reminder.draft.md) — an
  advisory `PostToolUse` hook that nudges a worker repeating an identical tool call
- [Failure evidence audit](drafts/2026-11-04.failure-evidence-audit.draft.md) —
  classify failures only from evidence the work cannot write; two unanchored
  classifiers found (network class, Codex quota text)
- [Engine transcript replay](drafts/2026-11-04.engine-transcript-replay.draft.md) —
  recorded raw engine output replayed through the channel's parsers, no model
- [Postmortems](drafts/2026-11-04.postmortems.draft.md) — a dated record of why a
  bug escaped the process, ending in the guardrails added
- [Project review recommendations](drafts/2026-11-06.project-review-recommendations.draft.md) —
  ordered work to restore Python test collection, automate operational evidence,
  validate the Codex sandbox, and strengthen documentation navigation and checks
- [Premises review](drafts/2026-11-11.premises-review.draft.md) — which premises
- [Serving account evidence](drafts/2026-12-11.serving-account-evidence.draft.md) — which account and model served a finished attempt; superseded by the model observability spec.
  hold in the preview data, and an ordered list: run the single-layer A/B, then yield before features
- [Tool description rules](drafts/2026-11-04.tool-description-rules.draft.md) —
  writing rules for MCP tool text and a per-role token difference on every change
- [DeepSeek Harness as an engine](drafts/2026-11-04.dsh-engine.draft.md) — `dsh`
  headless as an off-by-default executor for custom and local accounts; ACP later

### Runbooks

- [NanoClaw worker template: setting up a node](runbooks/2026-10-16.nanoclaw-worker-setup.ref.md) —
  user-owned artifacts, the isolation runtime, environment
- [Native worker, Phase 4](runbooks/2026-12-09.native-worker-phase4.ref.md) —
  install, local image, routing Claude and Codex Mode A, smoke, reading the gate
- [Workspace cleanup](runbooks/2026-10-24.workspace-cleanup.ref.md) — enabling it,
  dry run first, the archive root, restore and reason codes
- [Task inputs smoke](runbooks/2026-10-30.task-inputs-smoke.ref.md) — operator-run
  Docker session check of materialized inputs; not yet run
- [Session quota smoke](runbooks/2026-10-30.session-quota-smoke.ref.md) — operator-run
  Docker check that NanoClaw sessions carry pool `--cpus`/`--memory`; ASSIST
  procedure when no daemon is available; not yet run
- [OOM evidence smoke](runbooks/2026-10-31.oom-smoke.ref.md) — disposable
  `--memory 64m` probe, `OOMKilled`/`ExitCode` via the channel's reader, `docker kill`
  negative control; not yet run
- [Single-layer experiment](runbooks/2026-11-04.single-layer-experiment.ref.md) —
  historical P7 A/B procedure; never run, and the arm it drives has been removed
- [OneCLI policy bridge failure](runbooks/2026-11-11.onecli-policy-bridge.ref.md) —
  tasks blocked `env_repository_unreachable` with `rearm_exhausted`: detect P2028 on the host,
  restart `onecli`, unblock the tasks
- [Public proxy tunnel going stale after a host restart](runbooks/2026-11-17.public-proxy-tunnel.ref.md) —
  a public dashboard URL that times out after a host restart while the local
  `/healthz` is fine: stop the stale `sshd-session` listeners on the VPS, confirm
  the public URL, and set `ClientAliveInterval` / `ClientAliveCountMax` as a
  prevention note
- [Execution chains never admitting work after Setup saves chains](runbooks/2026-11-18.execution-chains-no-worker.ref.md) —
  tasks of configured difficulties stay `ready` and `POST /api/tasks/claim`
  keeps returning `204` after chains are saved in Setup: a worker admits a route
  only when its pool `capabilities` declare `execution-chains-v1` plus the
  adapter `nanoclaw:harness`/`nanoclaw:executor` capability IDs; PATCH the pool
  `capabilities` and recycle idle instances one at a time (see the runbook)
- [Independent review gate failures and manual acceptance](runbooks/2026-11-18.independent-review-gate.ref.md) —
  a parent stuck `in_review` under `review.independent`: reviewer `401 token_expired`,
  `422` result shape, `no_review_head`; read-only diagnosis, switching the project
  override, and answering the manual review decision

### Reports

- [Codex security acceptance (2026-11-29)](reports/2026-11-29.codex-security-acceptance.ref.md) —
  unified runner receipt: worker isolation measurement, deterministic checks, blocked
  runtime layer (no bwrap/docker/apparmor_parser; profile v2 never loaded); no deploy
- [Checkpoint representation comparison (2026-11-21)](reports/2026-11-21.checkpoint-representation-comparison.ref.md) —
  hidden Git refs vs the current hash-verified checkpoint across the §5 dimensions, restore into a later
  attempt, workspace cleanup archive/restore and unsafe-revert detection; the current format is kept
- [Native worker delivery toolchain parity audit and fix (2026-12-13)](reports/2026-12-13.native-delivery-toolchain-parity.ref.md) —
  delivery gate and fallback command/version inventory, ownership boundaries (base image vs.
  project layer vs. lockfile bootstrap), before/after effective project runtime evidence, and
  CI/release regression gates
- [Native deliver gate in a no-network session (2026-12-17)](reports/2026-12-17.native-deliver-gate-offline.ref.md) —
  why `argus-task deliver` cannot run its pre-push gate without a synced workspace and pnpm, what no repo
  change can fix, and the narrowest proposals
- [Credential proxy 495/502 diagnosis (2026-12-14)](reports/2026-12-14.credential-proxy-495-502.ref.md) —
  CONNECT 495 vs 502 codes, chatgpt.com TLS path, preflight 502 evidence vs retry policy, and
  proxy log fields for upstream failures
- [P4 interruption measurement (2026-11-15)](reports/2026-11-15.p4-interruption-measurement.ref.md) —
  30-day attempt counts by interruption kind, PR-reaching attempts, and the recommendation to keep the
  account-switch resume path unsupported; from a read-only export, with its limits
- [Repository preflight QA receipt (2026-11-04)](reports/2026-11-04.repository-preflight-qa.ref.md) —
  independent verification of merged PR #154 on `351f632`: exact-head CI, gates,
  each acceptance criterion, a real-forge probe, and the real-image suite that
  could not run (no Docker); no merge, no deploy
- [Single-layer experiment QA receipt (2026-11-04)](reports/2026-11-04.single-layer-experiment-qa.ref.md) —
  independent verification of merged PR #200 on `82581df`: exact-head CI, gates,
  each acceptance criterion, and the two `pr_opened` emitters; no host run, no result
- [Session quota recovery (2026-10-30)](reports/2026-10-30.session-quota-recovery.ref.md) —
  commit `64b8d8c` unrecoverable; reimplemented pool→`CONTAINER_*_LIMIT` propagation,
  `session_quota` evidence, Docker ASSIST runbook; live daemon still a blocker
- [Disk guard investigation (2026-10-29)](reports/2026-10-29.disk-guard-investigation.ref.md) —
  who runs the loop, `io.stat` vs `docker ps --size`, cleanup dry run on warn,
  pause vs leases and stall detection; spec-update plan for the disk-guard draft
- [Workspace cleanup exact-head review (task f9a048fa)](reports/2026-10-24.workspace-cleanup-review.ref.md) —
  independent P1–P3 review of the merged cleanup feature; non-git state and
  committed secrets explicitly not total preservation
- [Workspace cleanup QA receipt (task f9a048fa)](reports/2026-10-24.workspace-cleanup-qa.ref.md) —
  commands, exit statuses, restore proof, Biome/`make check`, CI probe, limitations
- [Workspace cleanup delegate review extract](reports/2026-10-24.workspace-cleanup-delegate-review.ref.md) —
  verbatim independent `argus-delegate --read-only` report at baseline SHA `60576ab…`
  (P3-2 later fixed in PR #114; final-head review stored outside git)

### Research

- [NanoClaw integration spike](research/2026-10-14.nanoclaw-integration.research.md) —
  channels, credentials, drivers

- [Task workspace ownership visibility](research/2026-10-29.workspace-ownership.research.md) —
  task detail view: owner, location kind, changes/checkpoint availability (draft §4)
- [Focused task detail view](research/2026-10-29.task-detail-view.research.md) —
  journey map, gaps, stream filtering, recommendations
- [Agent resource hygiene investigation](research/2026-10-29.agent-resource-hygiene.research.md) —
  session container inheritance of pool limits, oom_score_adj and CPU shims, OOM detection, spec-update plan
- [Auth health investigation](research/2026-10-29.auth-health.research.md) —
  derivability of the last-accepted and last-rejected timestamps, Claude's stream auth-failure signal (2.1.296),
  Codex `auth_expired` path, and the spec-update plan
- [Agent shell command guard](research/2026-10-29.command-guard.research.md) —
  Claude/Codex hook registration, Codex pin, failure class, event, setting, rule list
- [Bounded startup and recovery](research/2026-10-29.bounded-recovery.research.md) —
  start throttle location, one-resume rule, unknown outcome audit (draft bounded-recovery)

- [Preferred models](specs/model-selection.spec.md)
- [Task difficulty, executor routing and escalation](specs/task-difficulty.spec.md) — trivial tasks prefer
  the local Strata account and Cursor `composer-2.5`; the executor chain and escalation follow the level.
- [Task models](specs/task-models.spec.md) — pin a queued task's harness engine/model
  and executor/model; narrows its leases, no fallback chain; read-only route
  diagnostic (3.5)
- [Model policy operation](runbooks/2026-10-17.model-selection.ref.md)
- [Project agent images](runbooks/2026-10-17.project-agent-images.ref.md) —
  base × tools × project layers, building and pointing a pool at one
- [Validating Claude and Codex as executors](runbooks/2026-10-21.executor-layer-validation.ref.md) —
  procedure, not yet run
- [Reply fencing activation](runbooks/2026-10-24.reply-fencing-activation.ref.md) —
  containment and manual activation of the cross-task reply fence
- [Cursor executor fleet smoke](runbooks/2026-10-18.cursor-fleet-smoke.ref.md) —
  completed parent verification of delegated `composer-2.5` (2026-10-18)

### Postmortems

- [Dashboard Google sign-ins died after an hour and looked healthy](postmortems/2026-12-25.google-login-refresh.ref.md) —
  the refresh used the wrong OAuth client, and the rejection was reported as a timeout (#843)
- [Native artifact tasks could never complete](postmortems/2026-12-25.native-artifacts-not-listed.ref.md) —
  the native worker never listed the attempt's uploads in the result
- [Native workers dropped the structured data of every completion](postmortems/2026-12-23.native-completion-data-dropped.ref.md) —
  no-op markers and routine findings never reached the API after the NanoClaw removal
- [Worker tests hung CI because the temp root was not trusted](postmortems/2026-12-19.ci-pytest-hang.ref.md) —
  a store below `/tmp` was refused, 13 tests waited forever and no job had a time limit (#784)
- [Integration validation and credential changes failed open](postmortems/2026-11-12.integration-rbac-validation.ref.md) —
  incomplete protocol, authorization and store evidence masked validation and cancellation failures
- [Repository preflight blamed credentials when OneCLI published no policy rule](postmortems/2026-11-05.onecli-policy-rule-materialization.ref.md) —
  a P2028 in the gateway's rule publication looked like a push-permission failure
- [Worker instance directory permission denial under launcher](postmortems/2026-11-04.launcher-instance-permission.ref.md) —
  unprivileged API fallback to helper container and OSError handling (#194)
- [Pre-push checks rewrote the repository](postmortems/2026-11-04.pre-push-git-env.ref.md) —
  git's hook variables reached a test's `git init`; the hook now unsets them

### Releases

One document per released version, in [`releases/`](releases), written by
`make release`. Indexed as a series rather than file by file: the filenames are
`YYYY-MM-DD.vX-Y-Z.ref.md` and sort chronologically.
