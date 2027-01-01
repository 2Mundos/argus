# Specs index

Every spec in this directory with its status, kept in sync by
`scripts/check_specs.py` (CI and pre-push fail otherwise; regenerate with
`python3 scripts/check_specs.py --write-index`). Status meanings:

- `implemented`: main does what it says.
- `partial`: some of it is not built yet; its **Open items** section lists what.
- `draft`: proposed or agreed, not built.
- `deferred`: parked; not planned for now.
- `superseded`: replaced by the spec it links.

| Spec | Status |
| --- | --- |
| [Global account selection](account-selection.spec.md) | `implemented` |
| [Account usage](account-usage.spec.md) | `implemented` |
| [Agent hygiene: lost/gone aggregates, bounded archiving and alerts](agent-hygiene.spec.md) | `implemented` |
| [Agent container resource hygiene: OOM priority and CPU count](agent-resource-hygiene.spec.md) | `partial` |
| [Browser-helper validation assets (isolated Chromium)](browser-helper-validation.spec.md) | `partial` |
| [Built-in Orchestrator Runtime](builtin-orchestrator.spec.md) | `implemented` |
| [Changed-only checks](changed-only-checks.spec.md) | `implemented` |
| [Claude accounts: import, dedicated login, renewal](claude-accounts.spec.md) | `implemented` |
| [Codex accounts: import, dedicated login, engine selection](codex-accounts.spec.md) | `implemented` |
| [Codex hook trust](codex-hook-trust.spec.md) | `partial` |
| [Codex worker sandbox profile (profiles candidate)](codex-sandbox-profile.spec.md) | `partial` |
| [Command guard](command-guard.spec.md) | `implemented` |
| [Command palette and shortcuts](command-palette.spec.md) | `implemented` |
| [Copilot accounts: import, executor lease, delegated CLI](copilot-accounts.spec.md) | `deferred` |
| [Cost view](cost-view.spec.md) | `implemented` |
| [Credential proxy (replacing OneCLI)](credential-proxy.spec.md) | `implemented` |
| [Cursor accounts: import, executor lease, delegated CLI](cursor-accounts.spec.md) | `implemented` |
| [Custom OpenAI-compatible accounts](custom-accounts.spec.md) | `implemented` |
| [Custom OpenAI-compatible harness](custom-harness.spec.md) | `implemented` |
| [Dashboard action feedback](dashboard-actions.spec.md) | `implemented` |
| [Dashboard navigation](dashboard-navigation.spec.md) | `implemented` |
| [Dashboard live data performance](dashboard-performance.spec.md) | `implemented` |
| [Dashboard PWA](dashboard-pwa.spec.md) | `implemented` |
| [Dashboard visual design](dashboard-visual.spec.md) | `implemented` |
| [Dashboard working indicator](dashboard-working.spec.md) | `implemented` |
| [Dependency download cache for native workers](dependency-cache.spec.md) | `partial` |
| [Disk pressure: bounded safe reclamation on native workers](disk-pressure.spec.md) | `partial` |
| [Engines, executors and the local model](engines.spec.md) | `implemented` |
| [Execution chains](execution-chains.spec.md) | `implemented` |
| [Failure classes](failure-classes.spec.md) | `partial` |
| [Fleet health](fleet-health.spec.md) | `implemented` |
| [Forge integrations: repository credentials per project](forge-integrations.spec.md) | `implemented` |
| [Gitea helper for workers (`argus-gitea-api`)](gitea-helper.spec.md) | `implemented` |
| [GitHub repositories](github-repositories.spec.md) | `implemented` |
| [Goals](goals.spec.md) | `implemented` |
| [Google (Antigravity) accounts: import, harness and executor lease, delegated CLI](google-accounts.spec.md) | `implemented` |
| [Home](home.spec.md) | `implemented` |
| [Host Worker Supervisor and Multi-Worker Scaling](host-worker-supervisor.spec.md) | `implemented` |
| [Instance export and import](instance-export.spec.md) | `implemented` |
| [Integrations: MCP connections and Kubernetes clusters](integrations.spec.md) | `partial` |
| [Internal Orchestrator](internal-orchestrator.spec.md) | `implemented` |
| [Knowledge Spec](knowledge.spec.md) | `implemented` |
| [Language validation](language-validation.spec.md) | `implemented` |
| [Launcher](launcher.spec.md) | `implemented` |
| [Live work](live-work.spec.md) | `implemented` |
| [Local Strata harness (failover)](local-harness.spec.md) | `implemented` |
| [Local workers](local-workers.spec.md) | `implemented` |
| [Structured Logging and Request Correlation Spec](logging.spec.md) | `implemented` |
| [Login clients](login-clients.spec.md) | `implemented` |
| [MCP operations](mcp-operations.spec.md) | `implemented` |
| [Merge queue: verify the merged result, then land it](merge-queue.spec.md) | `partial` |
| [Model-Facing Evals](model-facing-evals.spec.md) | `implemented` |
| [Model observability](model-observability.spec.md) | `implemented` |
| [Preferred models](model-selection.spec.md) | `implemented` |
| [Muse accounts: import, harness and executor lease, delegated CLI](muse-accounts.spec.md) | `partial` |
| [Native worker runtime and NanoClaw retirement](native-worker.spec.md) | `implemented` |
| [Onboarding](onboarding.spec.md) | `implemented` |
| [OneCLI cleanup: vault entries of terminated NanoClaw instances](onecli-cleanup.spec.md) | `superseded` |
| [Operations Spec](operations.spec.md) | `implemented` |
| [Path and type gate](path-gate.spec.md) | `implemented` |
| [Pool delete](pool-delete.spec.md) | `implemented` |
| [Pool editor](pool-editor.spec.md) | `implemented` |
| [PR steward: keep an approved pull request moving](pr-steward.spec.md) | `implemented` |
| [Pre-merge independent review workflow](pre-merge-independent-review.spec.md) | `implemented` |
| [Progress milestones](progress-milestones.spec.md) | `implemented` |
| [Project code availability](project-code-availability.spec.md) | `implemented` |
| [Project runtime images](project-runtime.spec.md) | `implemented` |
| [Project specs browser](project-specs.spec.md) | `implemented` |
| [Prompt-data isolation (task spec, knowledge, child tasks)](prompt-data-isolation.spec.md) | `implemented` |
| [Session resume: resume the same native conversation after an interruption](quota-resume.spec.md) | `partial` |
| [Releases](releases.spec.md) | `implemented` |
| [Review finding verification: structured findings, checked before they cost a round](review-finding-verification.spec.md) | `implemented` |
| [Review policy: review tiers by changed path, observed before enforced](review-policy.spec.md) | `implemented` |
| [Routines](routines.spec.md) | `implemented` |
| [Security hardening (2026-10-20 review, medium/low)](security-hardening.spec.md) | `implemented` |
| [Session continuity: one attempt stays one session](session-continuity.spec.md) | `partial` |
| [Settings](settings.spec.md) | `implemented` |
| [Single-layer experiment: the Claude harness codes without the delegate hop](single-layer-experiment.spec.md) | `superseded` |
| [Lightweight Single-Node Spec](single-node.spec.md) | `implemented` |
| [Stall visibility](stall-visibility.spec.md) | `partial` |
| [Storage usage: disk use by worker, task and cache family](storage-usage.spec.md) | `partial` |
| [Task archive](task-archive.spec.md) | `implemented` |
| [Task changes](task-changes.spec.md) | `implemented` |
| [Task checkpoint: keep a task's unpublished work across attempts and workers](task-checkpoint.spec.md) | `implemented` |
| [Task continuation](task-continuation.spec.md) | `partial` |
| [Task cost and budget](task-cost.spec.md) | `implemented` |
| [Task defaults](task-defaults.spec.md) | `implemented` |
| [Task deliverable](task-deliverable.spec.md) | `implemented` |
| [Task delivery process](task-delivery-process.spec.md) | `implemented` |
| [Task delivery](task-delivery.spec.md) | `implemented` |
| [Task dependencies](task-dependencies.spec.md) | `implemented` |
| [Task difficulty, executor routing and the hard tier](task-difficulty.spec.md) | `implemented` |
| [Task discovery and prerequisite evidence](task-discovery.spec.md) | `implemented` |
| [Task drafts](task-drafts.spec.md) | `implemented` |
| [Task edit](task-edit.spec.md) | `implemented` |
| [Task finalization](task-finalization.spec.md) | `implemented` |
| [Task graph](task-graph.spec.md) | `implemented` |
| [Task helpers (`argus-task`)](task-helpers.spec.md) | `implemented` |
| [Task inputs: hand bytes to a later attempt through `argus-worker`](task-inputs.spec.md) | `partial` |
| [Task live log](task-live-log.spec.md) | `implemented` |
| [Task models](task-models.spec.md) | `implemented` |
| [Task resumability preflight](task-resumability-preflight.spec.md) | `implemented` |
| [Task steering](task-steering.spec.md) | `implemented` |
| [Task workspace recovery: node-local preservation across worker instances](task-workspace-recovery.spec.md) | `implemented` |
| [Task workspace: a stable per-task git workspace, checked before the model](task-workspace.spec.md) | `implemented` |
| [Test hygiene checks](test-hygiene.spec.md) | `implemented` |
| [Threat model](threat-model.spec.md) | `draft` |
| [Desktop Tray](tray.spec.md) | `implemented` |
| [Worker launch and node capabilities](worker-launch.spec.md) | `implemented` |
| [Worker Lifecycle and Task Coordination Spec](worker-lifecycle.spec.md) | `implemented` |
| [Questions from a native worker](worker-questions.spec.md) | `implemented` |
| [Worker Read Scope](worker-read-scope.spec.md) | `implemented` |
| [Workflow security](workflow-security.spec.md) | `draft` |
| [Workspace cleanup: terminated worker instance directories](workspace-cleanup.spec.md) | `implemented` |
| [Worktree dev isolation](worktree-dev-isolation.spec.md) | `implemented` |
