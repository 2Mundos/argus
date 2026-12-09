# deploy/worker-agent

The standalone Argus worker agent image (`argus-worker-agent`), built from
`node:22-trixie-slim` with no NanoClaw checkout, clone or patch
([native-worker.spec.md](../../docs/specs/native-worker.spec.md) §3.2, Phase 1).
**No runtime uses it yet**: NanoClaw, project images and pools are unchanged; the
native worker is Phase 3.

Contents: the OS toolchain (git, ssh, rsync, python3, uv, make, ripgrep, jq, wget, patch,
kubectl), the pinned coding CLIs (Claude Code, Codex, opencode, Cursor `agent`, Agy, Muse;
`dsh` only with `--build-arg ARGUS_DSH_ENABLED=true`; no Copilot), and everything in
[`packages/worker-tools/`](../../packages/worker-tools/README.md) at the in-image paths the
NanoClaw tools layer uses. It runs as uid 1000 (`node`). The build fails if the command guard
does not deny `rm -rf /`, the managed settings do not validate, a required binary is missing,
or a CLI does not answer `--version`.

## Build

```sh
deploy/worker-agent/build.sh argus-worker-agent:dev
integrations/nanoclaw/engines/probe-worker-tools.sh argus-worker-agent:dev
```

`build.sh` stages a flat context from `packages/worker-tools/` and the reused install scripts
in `integrations/nanoclaw/` (pins: `integrations/nanoclaw/engines/engine-pins.sh`), then runs
`docker build`. CI (`worker-agent` job in `.github/workflows/quality.yaml`) builds and probes it.
