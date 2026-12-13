---
status: partial
created: 2026-10-20
updated: 2026-12-13
---

# Codex worker sandbox profile (default on; profiles candidate)

The profile switch is **implemented in code and tested offline**, and now
**defaults on** (`codex-bwrap`) for native Codex agent containers. The AppArmor and
seccomp profiles it applies are **candidates and have NOT passed a runtime test**: the
first real probe (profile v1, enforce mode, Docker) failed on the positive check,
`bwrap: Failed to make / slave: Permission denied`, and no task ever ran under the
profile. Profile v2 corrects the cause but is not loaded yet. Nothing here approves a
deploy, and the contract as a whole is **not met** until the probe passes. Pools that
cannot enforce the profile must set `ARGUS_CODEX_SANDBOX_PROFILE=off` explicitly.

The **host-native worker** (`argus-worker`) is a separate path: it applies the profile
only when its launcher writes `ARGUS_WORKER_CODEX_BWRAP=1` and an absolute
`ARGUS_WORKER_SECCOMP` into `worker.env`, which happens only when the installed
release's seccomp file validates; otherwise Codex is refused (fail closed). See
[native worker](native-worker.spec.md) 3.9. No live Codex run under this wiring has
been observed; `native-codex-proof.sh` is committed, not run.

# 1. Purpose and Scope

The Codex CLI runs commands inside its own Bubblewrap sandbox. Inside a NanoClaw
worker container, Docker's default AppArmor and seccomp profiles deny the user
and mount namespaces Bubblewrap needs (`Failed to make / slave`), so Codex tasks
that need that sandbox are blocked.

This spec describes a **default-on, per-pool** security profile for Codex workers
that would allow only what Bubblewrap needs, the explicit `off` escape hatch when
architecture cannot enforce it, and the evidence required before relying on it.

In scope:

- The candidate artifacts in
  [`packages/worker-tools/security/`](../../packages/worker-tools/security/):
  an AppArmor profile and a seccomp profile, each a small delta over the Docker
  defaults, with sources and hashes in
  [`PROVENANCE.md`](../../packages/worker-tools/security/PROVENANCE.md).
- The operator procedure that would prove them, in
  [`RUNBOOK.md`](../../packages/worker-tools/security/RUNBOOK.md), and the
  offline checks (`scripts/validate-offline.sh`).
- The per-worker opt-in that applies them (decision 4): where it is configured, how
  it reaches the container, and what it refuses.

# 2. Non-Goals

- Loading the AppArmor profile on any host. That needs root and is an explicit
  operator action (RUNBOOK step 1); provisioning never does it.
- Applying the profile to gateways, auxiliary containers, other providers, a Codex
  CLI delegated from another provider (`argus-delegate`), or hosts with
  `ARGUS_CODEX_SANDBOX_PROFILE=off`.
- `--privileged`, `CAP_SYS_ADMIN`, `unconfined`, global sysctls, or any
  credential handling.
- Disabling the Codex internal sandbox as a workaround.

# 3. Decisions Made

1. **Candidates only.** The artifacts compile offline (`apparmor_parser -QK -S`,
   JSON validity, `defaultAction` of `SCMP_ACT_ERRNO`). Compiling proves syntax,
   not that Bubblewrap works.
2. **Smallest delta.** AppArmor: `deny mount,` becomes an allow-list of the mount
   kinds Bubblewrap uses, plus `pivot_root`. seccomp: four conditional allow
   rules (`unshare`, `clone`, and `mount`/`umount2`/`pivot_root`) for processes
   without `CAP_SYS_ADMIN`. Only `rslave -> /` is demonstrated necessary (kernel log, below); the
   rest are deduced from source and labelled candidates. AppArmor `options=(...)` matches
   the **exact** flag set, so each rule lists `rw` and, where bubblewrap passes it,
   `silent` (MS_SILENT); v1 omitted both and was denied
   (`flags="rw, silent, rslave"`, `info="failed flags match"`). v2 lists them and drops the
   unobserved `remount,bind` rule and the option-less tmpfs rule. The `/**` mount targets
   are deliberately broad until narrowed from audit logs (RUNBOOK step 4).
3. **If proof fails, the task stays blocked.** When the only route is
   `unconfined`, `--privileged`, `CAP_SYS_ADMIN`, or a global sysctl, the Codex
   task remains blocked and the blocker is reported to the owner. The internal
   sandbox is not turned off, and the profile is not relaxed to make it pass.
4. **Default on: one pool env, fixed profile, explicit off.** Implemented.
   - *Where.* The pool's existing `env` (`PUT/PATCH /api/pools/{name}`): the variable
     `ARGUS_CODEX_SANDBOX_PROFILE`. Accepted values: unset/blank (same as
     `codex-bwrap` — **default on**), `codex-bwrap`, or `off` (disable for
     architectures that cannot enforce AppArmor/seccomp, e.g. private inner Docker).
     Any other value refuses. Argus copies pool `env` into the NanoClaw **host**
     container (`fleet/runtimes.py`), which is the host process's `process.env`.
     Example disable: `PATCH /api/pools/<pool>` with
     `{"expected_version": "<pool.version>", "env": {"ARGUS_CODEX_SANDBOX_PROFILE": "off"}}`.
     It takes effect for NanoClaw host containers created afterwards; this change
     recycles nothing.
   - *Path.* `composeSessionSpec` resolves the session's provider exactly as spawn does
     (session, then group, then `claude`). Only provider `codex` gets
     `ContainerSpec.securityProfile = "codex-bwrap"` on the **agent** container when
     the profile is on, a closed token, not a flag. `validateSpec` refuses the token
     on any other role or any other value. The Docker driver maps the token to fixed
     options: `--security-opt apparmor=argus-codex-worker` and
     `--security-opt seccomp=<install>/security/argus-codex-worker.seccomp.json`,
     appended after the unchanged `--cap-drop=ALL` / `no-new-privileges` / `--init`.
   - *Not configurable by the agent.* The variable lives in the host process; it is
     not forwarded into the agent container's environment. No profile name, path or
     flag comes from the worker, the agent, or the session spec.
   - *Installed by tracked artifacts.* `install.sh` copies the driver module, tests
     and the seccomp JSON into the checkout and patches `drivers/types.ts`,
     `drivers/docker-driver.ts` and `container-runner.ts` idempotently (a second run
     changes nothing). `deploy/nanoclaw-host/entrypoint.sh` treats unset as
     `codex-bwrap`, accepts `off`, and refuses unknown values / inner-docker+on.
5. **Fail closed, no fallback.** Each of these refuses (non-retryable) and nothing is
   created: a value other than `codex-bwrap` or `off` (checked for every provider, so
   a typo is never silent policy); a private inner Docker daemon when the profile is
   on (`nanoclaw-sandbox` must set `off`); a seccomp file that is missing, unreadable,
   not JSON, not an object, without syscall rules, or whose `defaultAction` does not
   deny; a daemon whose `docker info` does not report both AppArmor and seccomp; a
   seccomp path containing a comma or whitespace; and any failure of the enforcement
   probe (decision 6).
6. **Enforcement is proven on the daemon, per spawn, before the task.** `docker info`
   only says AppArmor exists; it does not say the profile is loaded or enforcing. So
   before `docker create` for a profiled agent the driver runs one disposable container
   on the same daemon (so a remote daemon is the one asked) with the agent's image and
   hardening flags plus the two profile options, `--network none`, `--read-only`,
   `--pull=never`, small pids/memory limits, **no mounts, no env, no credentials**, and
   entrypoint `cat /proc/self/attr/current /proc/self/status`. It requires the label
   `argus-codex-worker (enforce)`, `NoNewPrivs: 1`, `Seccomp: 2` and an empty `CapEff`.
   `complain`, `unconfined`, another profile, an unreadable label, a profile that is not
   loaded (runc `change_onexec ... label not found`, observed) or a probe that cannot run
   all refuse. A pass is cached per client and image for 30 s. Cost: one short container per
   profiled spawn at most every 30 s. Limit: it proves the state at probe time, not for the
   life of the session, and the container that actually runs is not re-read after start.
   The seccomp JSON is read by the `docker` CLI on the host process's side and inlined
   to the daemon; the AppArmor profile lives in the daemon's kernel and is only visible
   through this probe.
7. **Adoption never downgrades.** `prepare` returns an existing session container
   (idempotency on key). With the profile on, the driver first inspects its real host
   config (only `SecurityOpt`, `CapDrop`, `CapAdd`, `Privileged`, `AppArmorProfile`,
   `Init`; never `Config.Env`) and adopts it only if it carries exactly
   `no-new-privileges`, `apparmor=argus-codex-worker`, a `seccomp=` whose content equals the
   installed JSON, `CapDrop=[ALL]`, no `CapAdd`, not privileged, init, and the profile
   still enforces. Anything else is refused and the container is left untouched (not
   stopped, not removed: it may belong to another lease). With `off`, adoption is
   unchanged and reads nothing. Labels alone are never trusted.
8. **A backend that cannot realize the profile refuses it.** `DriverCapabilities` gains
   an optional `securityProfiles`; the Docker driver lists `codex-bwrap`. `validateSpec`
   denies a profile the driver does not list (or any when no capabilities handle is given),
   and the spawn path checks `capabilities().securityProfiles` right after composition,
   before claiming the session. The inner-daemon refusal (`ARGUS_NANOCLAW_INNER_DOCKER`)
   stays as an extra guard when the profile is on.
9. **`.git` stays read-only inside `workspace-write`.** Codex's `workspace-write`
   Bubblewrap sandbox mounts `<workdir>/.git` read-only (`--ro-bind`) and isolates
   network (`network_access = false`), which blocks direct `git add`/`git commit` on
   `.git/index.lock` and direct in-sandbox HTTPS proxy calls (`EPERM` / `network_error`)
   from `argus-task wait`, `pr-ready`, and `ci-digest`. Native Codex `repository:write`
   tasks do not add `.git` to `writable_roots`, do not enable `network_access`, and do
   not switch to `danger-full-access`; instead they keep `.git` read-only and add only
   `<group_dir>/argus-task-git-bridge` to `sandbox_workspace_write.writable_roots` for
   the host-validated `GitBridgeRelay` (`argus-task commit`, bridged `argus-task deliver`,
   mediated read-only `forge_read` for `wait`/`pr-ready`/`ci-digest`, and the read-only
   `.git` `waiting.json` fallback; [native worker](native-worker.spec.md) 3.11). Read-only
   tasks run with `sandbox_mode = "read-only"` and no extra writable roots.

# 4. Open Questions

## Open items

- Decisions on the AppArmor/seccomp profiles (3) are not met at runtime: profile v1
  failed the first real probe (`Failed to make / slave`) and v2 has never been
  loaded or probed. The spec moves to `implemented` when an operator loads v2 and a
  probe reaching `ALL-AS-EXPECTED` on the real image is attached as evidence.

- Does the probe reach `ALL-AS-EXPECTED` on the real image? One run: **no**. v1 failed to bootstrap
  (`Failed to make / slave`); v2 is untested. Evidence: `2026-10-20` probe log in the evidence folder.
- Which mount destinations actually occur, so `/**` can be narrowed?
- Whether rebinding under the broad bind rule can undo Docker's masked paths
  (`mask-bypass` in the probe).
- Whether moby/profiles `main` equals the profile vendored in the installed
  Docker, and whether Bubblewrap 0.11.0 matches the `main` revision read.
- Whether a kernel or Ubuntu upgrade changes the unprivileged-userns policy.
- Who installs the profile on a node (operator tooling, never the worker). Still open:
  there is deliberately no automation.
- Whether `remount,bind` (bubblewrap's fallback without `mount_setattr(2)`) is ever needed;
  v2 does not allow it. A `DENIED` line in the kernel log would name the exact flags.
- Whether `nanoclaw-sandbox` (private inner daemon) can ever be supported; refused now.
- Whether a Codex CLI delegated from another provider should be covered; excluded now.

# 5. Constraints

- Single-node and no new required service ([single-node](single-node.spec.md)):
  the profile is a file on the node plus Docker options; nothing new runs.
- `--cap-drop=ALL` and `no-new-privileges` stay; nothing privileged,
  `SYS_ADMIN`, `unconfined`, or global sysctl.
- Root is needed to load a profile, so loading is an operator action, never a
  worker action.
- Offline and probe scripts use `$TMPDIR` (scratch), not a shared temporary
  directory, and the probe pipeline must propagate failure (`pipefail`).
- Without the profile loaded, the container does not start (runc error at start, not
  at create); see decision 6. Never a silent fallback.

# 6. Implementation Consequences

Ready in code (verified offline by `packages/worker-tools/security/scripts/verify-install.sh`:
install twice into a disposable pristine checkout, `tsc --noEmit`, the real driver and
composition tests; and `UPGRADE_FROM=` an already-installed v1 checkout, which must end
byte-identical to the pristine install):

1. `integrations/nanoclaw/argus-codex-sandbox.ts` (+ two test files),
   `patch-codex-sandbox.py` (the idempotent, upgrading patches `install.sh` runs),
   the `entrypoint.sh` guard, `provision.sh` running the tests.
2. The candidate profiles (AppArmor v2), `PROVENANCE.md`, `RUNBOOK.md` and its scripts;
   `probe.sh` now treats a sandbox that does not bootstrap as `BOOTSTRAP-FAILED` (exit 3,
   every dependent check `NOT_EXECUTED`) and cannot pass a negative check that failed
   before its command started.
3. `packages/worker-tools/security/acceptance.py` (+ `tests/test_security_acceptance.py`):
   the unified operator acceptance runner. It wraps the existing offline validator and
   `probe.sh` (it does not reimplement them), measures isolation from `/proc` and PATH,
   and writes a bounded JSON receipt. `make codex-security-acceptance` is the entry point.

**Not proven, and not claimed:**

1. Bubblewrap under the profiles: v1 failed at the first mount; v2 has not been loaded or run.
2. Whether a real Docker daemon accepts every generated option and reports the output the
   probe parser expects: tests use a recording CLI (the label/status layout is taken from
   the real probe log).
3. The spawn-path capability gate in `container-runner.ts` is covered through its helper and
   `validateSpec`, not by running `spawnContainer`.
4. The first real spawn with the profile on (the default) is the first time a task runs under it.

Next, each its own PR: the operator reloads AppArmor v2 and attaches a passing probe log as a
dated report; narrow the `/**` mount rules; keep `off` only where architecture requires it.

## Verification boundary

- **Operator entry point:** `make codex-security-acceptance` runs
  `packages/worker-tools/security/acceptance.py`. One runner covers both the sandbox
  profile and the trusted-hook proof ([codex-hook-trust](codex-hook-trust.spec.md)).
  - **Deterministic layer** (CI-safe with `--offline`): bun unit suites, the patcher
    pytest, `scripts/validate-offline.sh` when `apparmor_parser` and `jq` exist,
    artifact digests, observed agreement with
    `installed-provider-preflight.ts`, `provider-source` (no hook/sandbox bypass;
    needs `--runner-root`, else `pending`), and `profiles-match-provenance` (file
    sha256 vs `PROVENANCE.md`; mismatch is `failed`). These do **not** prove runtime
    safety; a green offline receipt still lists runtime checks under `pending`.
  - **Runtime layer** (operator host with the measured boundary): `scripts/probe.sh`
    inside a disposable container (scheduled only with **both** `--image REF` and
    `--image-digest sha256:…`, and only after `docker image inspect` RepoDigests
    contain that digest — mismatch is `failed`, never a pass), and the
    installed-provider e2e. Receipt runtime fields (`sandboxProbe`,
    `installedProviderE2e`, `hookTrustE2e`) are `null` when those checks were not
    executed, else `{status, detail}`. Never mark a runtime check `passed` on
    deterministic evidence alone.
  - **Local-runtime** (`hook-trust-e2e`): `bun tests/e2e/codex-hook-trust-e2e.ts`
    (non-offline; needs `codex` + `bun`). It proves the guard hook denies inside a
    real codex app-server in this worktree; it does **not** prove the installed
    provider and does **not** prove the sandbox profile. A denial failure is
    `failed`, not a warning; `--offline` or missing tools leave it `pending`.
- Other commands (detail under the runner, still valid alone):
  - `packages/worker-tools/security/scripts/verify-install.sh <nanoclaw-git-checkout>`
  - `packages/worker-tools/security/scripts/validate-offline.sh`
  - `packages/worker-tools/security/scripts/probe.sh` (see
    [RUNBOOK](../../packages/worker-tools/security/RUNBOOK.md))
- Verified: offline / deterministic only on the current worker. The profile switch, the
  patches and the generated Docker options are tested with a recording Docker CLI
  (`integrations/nanoclaw/argus-codex-sandbox.test.ts`, `argus-codex-sandbox-composition.test.ts`).
- Not verified: Bubblewrap under the profiles. v1 failed the first real probe and v2
  has not been loaded or run; whether a real Docker daemon accepts every generated
  option; the spawn path in `container-runner.ts` through `spawnContainer`; the first
  real task under the default-on profile. The contract is not met until a passing
  probe log is attached as a dated report. Live acceptance on this worker remains
  **BLOCKED** (measured: no `bwrap`, no `docker`, no `apparmor_parser`, `unshare -U`
  denied). Nothing here authorizes deploy or activation.
