---
status: partial
created: 2026-10-20
updated: 2026-12-30
---

# Codex worker sandbox profile (profiles candidate)

The switch is implemented and tested offline. The AppArmor and seccomp profiles it applies
are **candidates and have NOT passed a runtime test**: the first real probe (profile v1,
enforce mode, Docker) failed on the positive check, `bwrap: Failed to make / slave:
Permission denied`. Profile v2 corrects the cause but has no recorded probe. No live Codex
run under this wiring has been observed; `native-codex-proof.sh` is committed, not run.

# 1. Purpose and Scope

The Codex CLI runs commands inside its own Bubblewrap sandbox. Inside a worker container,
Docker's default AppArmor and seccomp profiles deny the user and mount namespaces
Bubblewrap needs (`Failed to make / slave`), so Codex tasks that need it are blocked.

This spec describes the security profile for Codex session containers that allows only what
Bubblewrap needs, and the evidence required before relying on it. In scope:

- The candidate artifacts in
  [`packages/worker-tools/security/`](../../packages/worker-tools/security/): an AppArmor
  and a seccomp profile, each a small delta over the Docker defaults, with sources and
  hashes in [`PROVENANCE.md`](../../packages/worker-tools/security/PROVENANCE.md).
- The operator procedure that would prove them, in
  [`RUNBOOK.md`](../../packages/worker-tools/security/RUNBOOK.md), and the offline checks
  (`scripts/validate-offline.sh`) and the check of the worker's wiring
  (`scripts/native-codex-proof.sh`).
- How the worker applies them and what it refuses (decisions 4 and 5).

# 2. Non-Goals

- Loading the AppArmor profile on any host. That needs root and is an explicit
  operator action (RUNBOOK step 1); the launcher never does it.
- Applying the bwrap switch to other harnesses, or to a Codex CLI delegated from another
  harness (`argus-delegate`).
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
4. **The launcher turns it on; the worker applies it.** `argus worker setup` writes
   `ARGUS_WORKER_CODEX_BWRAP=1` and an absolute `ARGUS_WORKER_SECCOMP` into the worker's
   environment only when the installed release's seccomp file validates; otherwise it
   records that in `$ARGUS_HOME/worker.codex-refusal` and Codex stays refused.
   `ARGUS_WORKER_APPARMOR` names the AppArmor profile (default `argus-codex-worker`).
   `runner.py` passes both as `--security-opt` next to the unchanged `--cap-drop ALL` and
   `no-new-privileges`. No profile name, path or flag comes from the agent or the task.
5. **Fail closed, no fallback.** The runner refuses a Codex container without both
   profiles, and a Codex turn refuses to start in a container that does not carry the
   bwrap marker (`env_guard_missing`). A profile that is not loaded fails the container
   start. The worker does not probe that the loaded profile enforces.
6. **`.git` stays read-only inside `workspace-write`.** Codex's `workspace-write`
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

7. **A check that proved nothing does not pass.** `validate-offline.sh` and
   `native-codex-proof.sh` exit 3 (`BLOCKED`) when a tool, the image, a profile file or the
   worker's Codex settings are missing, or docker cannot run the probe container, and 1 when
   what they checked is wrong. `native-codex-proof.sh` reads
   `$ARGUS_HOME/worker-supervisor.env` as the launcher writes it, and takes the image from
   `ARGUS_AGENT_IMAGE`, which that file does not carry.

# 4. Open Questions

## Open items

- Decisions on the AppArmor/seccomp profiles (3) are not met at runtime: profile v1
  failed the first real probe (`Failed to make / slave`) and v2 has no recorded probe. The spec moves to `implemented` when an operator loads v2 and a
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
- Without the profile loaded, the container does not start. Never a silent fallback.

# 6. Implementation Consequences

1. `deploy/argus` (validates the seccomp file and writes the worker's environment),
   `apps/worker` `config.py`, `runner.py` and `sessions/codex.py`.
2. The candidate profiles (AppArmor v2), `PROVENANCE.md`, `RUNBOOK.md` and its scripts.
   `probe.sh` treats a sandbox that does not bootstrap as `BOOTSTRAP-FAILED` (exit 3, every
   dependent check `NOT_EXECUTED`) and cannot pass a negative check that failed before its
   command started.
3. `packages/worker-tools/security/test_codex_security.py` (in CI): the exit codes of both
   scripts against fake tools, and the profile files against the hashes in `PROVENANCE.md`.

Next, each its own PR: the operator loads AppArmor v2 and attaches a passing probe log as a
dated report; narrow the `/**` mount rules.

## Verification boundary

- Commands:
  - `uv run pytest -q -p no:cacheprovider apps/worker/tests/test_runner.py apps/worker/tests/sessions/test_codex.py scripts/test_launcher.py packages/worker-tools/security/test_codex_security.py`
  - `packages/worker-tools/security/scripts/validate-offline.sh`
  - `packages/worker-tools/security/scripts/probe.sh` and `native-codex-proof.sh`
    (operator, see [RUNBOOK](../../packages/worker-tools/security/RUNBOOK.md))
- Verified: offline only. The switch, the refusals and the generated Docker options are
  tested without a daemon.
- Not verified: Bubblewrap under the profiles, and a real Codex task under them. The
  contract is not met until a passing probe log is attached as a dated report.
