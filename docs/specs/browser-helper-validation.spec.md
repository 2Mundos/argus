---
status: partial
created: 2026-11-09
updated: 2026-12-25
---

# Browser-helper validation assets (isolated Chromium)

# 1. Purpose and Scope

Opt-in assets that let an operator check, on their own node, whether Chromium's
namespace sandbox can run **ON** inside a dedicated browser-helper container that
keeps Argus's container protections. They validate a candidate seccomp profile and
the hardened run shape. They do not integrate a browser into workers, the fleet or
the runtime images.

In scope:

- `deploy/browser-helper/seccomp/moby-default.json`: the pinned moby default
  profile, copied exactly (baseline).
- `deploy/browser-helper/seccomp/chromium-userns.json`: the candidate, the baseline
  plus exactly one appended unconditional allow rule for `clone`, `unshare` and
  `chroot`. `setns` is not added.
- `deploy/browser-helper/provenance.json`: source URLs, pinned commit, sha256 of
  both profiles and of the original evidence scripts they were adapted from.
- `deploy/browser-helper/smoke.mjs`: the in-container check over raw CDP.
- `scripts/browser_helper_smoke.py`: `check` (assets against provenance and the
  one-rule rule), `derive` (reproduce the candidate byte for byte) and `run`.
- Tests: `scripts/test_browser_helper_smoke.py`.

Related: [codex-sandbox-profile](codex-sandbox-profile.spec.md),
[project-runtime](project-runtime.spec.md), [security-hardening](security-hardening.spec.md).

# 2. Non-Goals

- No security approval and no production readiness. The candidate enables
  unprivileged user namespaces (new-user-namespace kernel attack surface) for any
  container that uses it; never apply it to agent runtimes.
- No worker, fleet, orchestrator or deployment wiring, no host AppArmor, sysctl or
  other global change, no loaded profile.
- No claim that the baseline equals the profile embedded in a given Docker engine;
  that was not verified.
- No Playwright (`chromiumSandbox: true`), GPU or external-network coverage.

# 3. Decisions Made

1. **Container shape.** uid/gid 1000, `--cap-drop=ALL`, `no-new-privileges`, the
   enforced `docker-default` AppArmor profile plus the candidate seccomp profile,
   private IPC, `--network=none`, read-only root, tmpfs `/tmp` for HOME and config,
   and bounds: 2g memory (no extra swap), 512 pids, 2 cpus, 1g shm, 512m tmpfs,
   `--ulimit core=0`, 90 s inside the container and a finite outside timeout in
   (0, 600] s (default 150). `--pull=never`. No sandbox-disabling
   flag, no `unconfined`, no privileged mode, no `SYS_ADMIN`.
   `assert_hardened` accepts only that exact option set: each option once, in one
   spelling, with the shipped candidate as the seccomp profile and HOME and
   `XDG_CONFIG_HOME` on the `/tmp` tmpfs. A missing, repeated or any other option is
   refused, because docker lets a later option override an earlier one.
2. **Image.** Required, never defaulted, and only an image ID or `name@sha256:digest`
   (tags move). It must already exist locally.
3. **Output.** A fresh absolute directory outside the repository, mode `0700`,
   owned by the caller; an existing directory must be empty and owned by the caller.
   The container writes as uid 1000, so `run` requires host uid 1000 and fails
   otherwise (no world-writable fallback). After the run the host re-verifies the
   artefacts independently of the script's own verdict: every required assertion
   present exactly once and `true`, a PNG whose hash matches, and a download whose
   hash equals the known served constant (not the hash the smoke reports).
   The container controls what sits in that directory, so the host never follows or
   waits on it: a symlink, FIFO or other special file fails the check, and each file
   is opened without following a link or blocking and read up to 64 MiB. The receipt
   is a new file renamed over `receipt.json`, which replaces a planted symlink or FIFO
   without opening it. A receipt that cannot be written is a warning on stderr and
   fails the run.
   `receipt.json` in the output directory records the docker argv, requested and
   resolved image ID, return code, bounded stdout/stderr, timeout outcome,
   cleanup errors and status, also on failure. Receipts hold machine-local IDs, so keep them in
   scratch, never in git.
4. **Fail closed.** `smoke.mjs` writes `all_pass=false` and exits 3 on any exception,
   including one raised outside its main flow (such as a failed browser spawn), or
   after an 80 s deadline. If the output directory is not writable, `result.json` cannot
   exist; the exit status is still 3 and `ALL_PASS=false` is on stdout, which the
   receipt keeps. Assertions: DOM and JS result, PNG screenshot and hash,
   download hash, `chrome://sandbox` "adequately sandboxed" with the Namespace layer,
   and for every process its full argv (no bypass flag), all four
   Uid/Gid fields 1000,
   `docker-default (enforce)`, NoNewPrivs 1, Seccomp 2, namespaces and capabilities.
   "Every process" is every live one in the container, whatever its name, except the
   smoke itself and its ancestors (the `timeout` wrapper), whose pids are recorded.
   The bypass flags are `--no-sandbox`, `--no-zygote-sandbox` and
   `--disable-{setuid,namespace,seccomp-filter,gpu,landlock}-sandbox`. Only a
   `--type=zygote` process may carry `--no-zygote-sandbox`: Chromium starts its second
   zygote with it on every run, and the launch and browser argv are checked for it.
   Container-level processes have all five capability sets empty. Inside Chromium's own
   single-uid user namespace the inheritable, permitted, effective and ambient sets are
   empty or exactly `CAP_SYS_CHROOT`, and empty for renderers; the bounding set there is
   recorded, not asserted, because the kernel fills it for every new user namespace and
   it grants nothing by itself. The
   outer user-namespace maps are recorded but no property of them is asserted. A live
   process whose `/proc` files cannot be read fails the run
   (`all_live_procs_inspected`); only a process that has exited (or is a zombie) is
   skipped.
5. **Lifecycle.** The container has a unique name and a label. An interrupt is SIGINT,
   SIGTERM or SIGHUP: how the operator's shell, service manager or closed terminal stops
   the command must not decide whether the container outlives it. On timeout, error or
   interrupt the run exits 1, and only that container is killed and `docker rm -f`ed; nothing is matched
   by name pattern. A cleanup command that exits non-zero, cannot start or hangs is
   reported, on stderr and in the receipt's `cleanup_errors`, and does not skip the
   next one or the receipt. The one exception is `rm -f` answering "No such
   container": `--rm` was faster and nothing is left. The run never states that the
   container was removed.

# 4. Open Questions

## Open items

- Security owner approval of the candidate for a dedicated browser-helper container.
- Playwright with `chromiumSandbox: true`, GPU, external network, other kernels and
  Docker versions, and heavier or longer browsing workloads.
- Whether the baseline matches a given Docker engine's embedded default.
- Behaviour if the host AppArmor policy later restricts user namespaces for
  `docker-default` (a loaded profile with `userns,` would be needed).
- Wiring a render check and the profile into the helper launch path (separate spec).

# 5. Constraints

- Python standard library and Node 22 builtins only; no new dependency.
- The two seccomp JSON files are byte-exact copies and are excluded from Biome.
- Run only on a node where a throwaway container is acceptable; the check never
  touches the preview install.

# 6. Implementation Consequences

- `deploy/browser-helper/`, `scripts/browser_helper_smoke.py`,
  `scripts/test_browser_helper_smoke.py`, `scripts/check_changed.py` (maps the assets
  to the test), `biome.json`.
- The CI `worker-agent` job (`deploy/worker-agent/engines/probe-argus-delivery.sh`)
  runs `smoke.mjs` in the same container shape and takes its exit status; it does
  not apply `run`'s host-side artefact verification.

```bash
python3 scripts/browser_helper_smoke.py check
python3 scripts/browser_helper_smoke.py run --image <sha256:id> --out /abs/fresh/dir
```

## Verification boundary

- Commands: `uv run pytest -q -p no:cacheprovider scripts/test_browser_helper_smoke.py`;
  `python3 scripts/browser_helper_smoke.py run …` (needs Docker).
- Verified: derivation, one-rule check, the exact option set, image, timeout and
  output-directory rules, output rejection, planted symlinks and FIFOs, failed, timeout
  and signal cleanup (fake docker)
  and the per-process assertions (fake `/proc` tree) at unit level; on 2026-11-09, real runs on Docker 29.5.2 with
  Chromium 156 passing the then 18 assertions with the candidate and failing closed
  with the baseline. Unit tests run `smoke.mjs` itself only up to a failed browser
  spawn (skipped without Node); its 19 assertions are exercised by the CI job above. The
  source evidence's earlier 17/17 replay is historical, not proof.
- Not verified: everything listed under Open items.
