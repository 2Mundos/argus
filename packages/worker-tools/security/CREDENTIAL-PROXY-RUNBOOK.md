# Runbook: credential proxy validation

Contract: [credential proxy spec](../../../docs/specs/credential-proxy.spec.md), section 4.
Three layers, from free and offline to a paid live call. Run from the Argus repo root
after `make setup`. No step needs or prints a real secret: the offline layers mint
stand-in secrets per run and fail if one shows up anywhere it should not.

## 1. Credential isolation (offline, CI)

```bash
make credential-isolation ARGS="--self-test --out /tmp/isolation.json"
make credential-isolation ARGS="--self-test --image argus-worker-agent:ci"   # needs docker
make credential-isolation ARGS="--break revoke"                             # one property broken
packages/worker-tools/security/acceptance.py --credential-isolation --self-test  # same, via acceptance.py
```

The proxy runs in-process in front of loopback fake upstreams; the workload is a local
process tree, or a container of `--image` on the host network. Six checks: no secret in
the workload env, in any `/proc/*/environ`, or in HOME and the CA mount (and no CA
key); an unleased host and another provider's route get no credential; another repository
on the leased forge gets `403` and no credential; a revoked lease fails on the next
request, both for a Mode A token and inside an open CONNECT tunnel. `--self-test` runs
unbroken (all must pass) and then each `--break` (its check must fail). Exit 0 passed,
1 failed, 3 blocked (docker missing with `--image`). CI runs the local form in the
`python` job and the `--image` form in the `worker-agent` job.

## 2. Engine harness (offline, installed CLIs)

```bash
make proxy-harness ARGS="--list"
make proxy-harness ARGS="--out /tmp/harness.json"                       # every scenario
make proxy-harness ARGS="--scenario codex-api-key-mode-a --out /tmp/h.json"
```

Runs each installed CLI (`claude`, `codex`, `opencode`, `agent`, `agy`, `muse`, `git`,
`argus-github-api`) with a clean HOME, the worker environment of the native-worker
spec (`HTTPS_PROXY`, the CA through `SSL_CERT_FILE` / `NODE_EXTRA_CA_CERTS` /
`GIT_SSL_CAINFO`, `NODE_USE_ENV_PROXY=1`, `GIT_HTTP_PROXY_AUTHMETHOD=basic`) and a lease
token or sentinel. The credential hosts resolve to fake TLS upstreams signed by a
harness CA (only through the proxy's own upstream verifier); every other host is a real
opaque tunnel, so telemetry and update checks are seen by host but never answered by
Argus. Per scenario the report lists the requests that reached a fake upstream (and
whether they carried the leased secret), the proxy's refusals, the CONNECTs it only
tunnelled, any direct connection the CLI made around the proxy (from `/proc/net/tcp`),
and any secret found in output, env or files (exit 1 if so). A CLI that is not installed
is `skipped`. Model output is canned, so a CLI may exit non-zero after the requests that
matter; the tables in the spec record which.

## 3. Live smoke (opt-in, one real model call)

For what offline runs cannot show (a real upstream answer, real OAuth, the hosts a full
model turn reaches): start a worker container from a native-worker pool whose account
uses the proxy, then inside it

```bash
ARGUS_LIVE_SMOKE=1 SMOKE_MODEL=<cheapest> packages/worker-tools/security/proxy-live-smoke.sh claude
ARGUS_LIVE_SMOKE=1 packages/worker-tools/security/proxy-live-smoke.sh git https://github.com/<owner>/<repo>.git
```

It checks the proxy wiring, runs one prompt (or `git ls-remote`) and prints PASS/FAIL.
Read the hosts and paths it reached from the API log (`credential proxy` lines carry
lease, mode, upstream host and status, never headers or bodies) and compare them with
the spec tables; update the spec with anything new. Pick the engine's cheapest model.
Never run this against the preview install.
