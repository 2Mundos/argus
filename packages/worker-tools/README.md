# worker-tools

Argus-owned tools that run inside a worker container. They live here, not under
`integrations/nanoclaw/`, so a worker image that is not NanoClaw can reuse them
([native-worker.spec.md](../../docs/specs/native-worker.spec.md) Phase 1).

## Layout

| Path | Contents |
| --- | --- |
| `argus-task.mjs`, `gitea-api.mjs`, `github-api.mjs` (+ `.d.mts`, tests) | In-container CLIs: `argus-task`, `argus-gitea-api`, `argus-github-api`. |
| `fixtures/gitea-api/` | Recorded Gitea API payloads for the helper tests. |
| `engines/` | `argus-delegate.mjs`, `livelog`, `milestones`, `usage`, `changes`, model policy and its defaults, the Anthropic redirect and bridge, `command_guard.py`, `commit_attribution.py`, `repeat_guard*.py`, `argus-git`, `git-hooks/`, `claude-managed-settings.json`, and their tests and fixtures. |
| `security/` | Codex sandbox profile (AppArmor, seccomp), `acceptance.py`, `scripts/`, runbook and provenance. |

The mirrored layout keeps the relative imports between these files intact.

## Consumers

- `integrations/nanoclaw/install.sh`, `deploy/worker-agent/engines/install-gitea-api.sh`
  and `deploy/worker-agent/engines/install-engines.sh` copy from here into an installed
  NanoClaw.
- `deploy/worker-agent/engines/apply-tools-layer.sh` stages these files into a flat
  Docker context, so in-image paths do not depend on this layout.
- `deploy/Dockerfile.api` ships `engines/model-policy.defaults.json`;
  `argus_api.model_policy` reads it.
- `make codex-security-acceptance` runs `security/acceptance.py`.

Engine install, pin and probe scripts and the layer Dockerfiles live in
`deploy/worker-agent/engines/`; the shared fixtures live in `fixtures/` here.
NanoClaw-specific TypeScript and its installer stay in `integrations/nanoclaw/`.
