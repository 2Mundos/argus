# worker-tools

Argus-owned tools that run inside a worker container
([native-worker.spec.md](../../docs/specs/native-worker.spec.md)).

## Layout

| Path | Contents |
| --- | --- |
| `argus-task.mjs`, `gitea-api.mjs`, `github-api.mjs` (+ `.d.mts`, tests) | In-container CLIs: `argus-task`, `argus-gitea-api`, `argus-github-api`. |
| `fixtures/gitea-api/` | Recorded Gitea API payloads for the helper tests. |
| `engines/` | `argus-delegate.mjs`, `livelog`, `milestones`, `usage`, `changes`, model policy and its defaults, the Anthropic redirect and bridge, `command_guard.py`, `commit_attribution.py`, `repeat_guard*.py`, `argus-git`, `git-hooks/`, `claude-managed-settings.json`, and their tests and fixtures. |
| `security/` | Codex sandbox profile (AppArmor, seccomp), `claude_project_settings.py`, `credential_isolation.py`, `proxy_harness.py`, `scripts/`, runbook, provenance and their tests. |

The mirrored layout keeps the relative imports between these files intact.

## Consumers

- `deploy/worker-agent/build.sh` stages these files into the `argus-worker-agent` Docker context.
- `deploy/worker-agent/engines/apply-tools-layer.sh` stages these files into a flat
  Docker context, so in-image paths do not depend on this layout.
- `deploy/Dockerfile.api` ships `engines/model-policy.defaults.json`;
  `argus_api.model_policy` reads it.
- `make credential-isolation` runs `security/credential_isolation.py`. The Codex profile checks are
  `security/scripts/` ([runbook](security/RUNBOOK.md)).

Engine install, pin and probe scripts and the layer Dockerfiles live in
`deploy/worker-agent/engines/`; the shared fixtures live in `fixtures/` here.
