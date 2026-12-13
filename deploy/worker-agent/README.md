# deploy/worker-agent

The standalone Argus worker agent image (`argus-worker-agent`), built from
`node:22-trixie-slim` with no NanoClaw checkout, clone or patch
([native-worker.spec.md](../../docs/specs/native-worker.spec.md) §3.2, Phase 1).
The host-native `argus-worker` runs task containers from it (`argus worker setup --native`);
NanoClaw, project images and pools are unchanged. A tagged release publishes it multi-arch; the launcher pulls it and falls back to a local build.

Contents: the OS toolchain (git, ssh, rsync, python3, uv, make, ripgrep, jq, wget, patch,
kubectl, gitleaks), the pinned coding CLIs (Claude Code, Codex, opencode, Cursor `agent`, Agy, Muse;
`dsh` only with `--build-arg ARGUS_DSH_ENABLED=true`; no Copilot), and everything in
[`packages/worker-tools/`](../../packages/worker-tools/README.md) at the in-image paths the
NanoClaw tools layer uses. It runs as uid 1000 (`node`). The build fails if the command guard
does not deny `rm -rf /`, the managed settings do not validate, a required binary is missing,
`gitleaks` is not the pinned version, or a CLI does not answer `--version`.

## Build

```sh
deploy/worker-agent/build.sh argus-worker-agent:dev
deploy/worker-agent/engines/probe-worker-tools.sh argus-worker-agent:dev
deploy/worker-agent/engines/probe-argus-delivery.sh --from-base argus-worker-agent:dev
```

`build.sh` stages a flat context from `packages/worker-tools/` and the install scripts
in `deploy/worker-agent/engines/` (pins: `deploy/worker-agent/engines/engine-pins.sh`), then runs
`docker build`. The launcher expects the tag `<registry>/argus-worker-agent:<ARGUS_VERSION>`
(see the [Phase 4 runbook](../../docs/runbooks/2026-12-09.native-worker-phase4.ref.md)). CI (`worker-agent` job in `.github/workflows/quality.yaml`) builds and probes it.
