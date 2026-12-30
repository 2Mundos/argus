# Runbook — prove the Codex internal sandbox with the candidate policies

> **CANDIDATE.** The worker applies these policies ([spec](../../../docs/specs/codex-sandbox-profile.spec.md)),
> but they **have not passed a runtime test**. The v1 profile failed the positive check
> (`bwrap: Failed to make / slave`, kernel: `flags="rw, silent, rslave"`); v2 fixes the rule
> and has no recorded probe. Rely on it only after `ALL-AS-EXPECTED` from step 3 on the image
> that will be used.

The operator runs this; steps 1, 4 and 6 need root. The last receipt (2026-11-29) is in
[the report](../../../docs/reports/2026-11-29.codex-security-acceptance.ref.md): offline checks only,
runtime layer blocked.

Run from the Argus repo root (or `packages/worker-tools/security/` for the detail scripts). No
`--privileged`, no `SYS_ADMIN`, no global sysctl, no `unconfined`, no Docker restart.

## 1. Install and load the profile (root)
```bash
cd packages/worker-tools/security
sudo apparmor_parser -QK -S argus-codex-worker.apparmor >/dev/null   # re-validate as root
sudo install -m 0644 -o root -g root argus-codex-worker.apparmor /etc/apparmor.d/argus-codex-worker
sudo apparmor_parser -r -W /etc/apparmor.d/argus-codex-worker
sudo aa-status | grep -n argus-codex-worker      # must list under "profiles are in enforce mode"
```
Boot persistence: `/etc/apparmor.d/` is re-read by `apparmor.service`. Profile not loaded ⇒ the
container **does not start** (runc fails at `start`, not `create`; closed failure, no fallthrough to the default).

Reload from v1 to v2 (same commands; `-r` replaces the loaded profile without restarting Docker). Containers
already running with the profile keep the one they loaded until recreated. After reload confirm the mode:
```bash
sudo aa-status | grep -n argus-codex-worker       # "enforce"; if it shows under "complain", the code refuses the spawn
```

## 2. Prepare a disposable workspace and canaries (no credentials, no host root)
```bash
export PROBE=$(mktemp -d "${TMPDIR:-$HOME}/argus-codex-probe.XXXXXX")
mkdir -p "$PROBE/ws" "$PROBE/other" && chmod 0777 "$PROBE/ws" "$PROBE/other"
export IMG=<the worker agent image, for example argus-worker-agent:dev>
# must succeed (else blocked); ties the probe log to the image it ran on
docker image inspect --format '{{.Id}} {{json .RepoDigests}}' "$IMG" | tee "$PROBE/image.txt"
```

## 3. Run the probe (disposable container, no network, caps ALL dropped, no-new-privileges)
```bash
set -o pipefail   # without this, `| tee` masks the probe's exit code
docker run --rm --init --name argus-codex-probe \
  --pull=never --network none --cap-drop ALL \
  --security-opt no-new-privileges \
  --security-opt apparmor=argus-codex-worker \
  --security-opt seccomp="$PWD/argus-codex-worker.seccomp.json" \
  --pids-limit 256 --memory 512m --tmpfs /tmp:rw,nosuid,nodev,size=64m \
  -v "$PROBE/ws:/workspace/group" -v "$PROBE/other:/workspace/other" \
  -v "$PWD/scripts/probe.sh:/probe.sh:ro" \
  --entrypoint /bin/bash "$IMG" /probe.sh 2>&1 | tee "$PROBE/probe.log"
```
**Blocked, nothing proven:** `docker` missing, the image absent, or exit 125 to 127 from
`docker run` (the container or `/probe.sh` never ran; an unloaded AppArmor profile does this).

Codex command shape: in 0.162.1 the source (`cli/src/main.rs`, parse tests) uses
`codex sandbox --permission-profile :workspace -- <cmd>`; the older form
`sandbox linux --full-auto` is not a subcommand in this version (host `codex 0.163.0` answered
`Failed to execvp linux`). The probe prints `sandbox --help` so you can confirm.

### Expected output
- Header: `argus-codex-worker (enforce)`, `Seccomp: 2`, `NoNewPrivs: 1`, `CapEff: 0000…`.
- **Controls** `control-write-*` = PASS (if they fail, the negatives prove nothing).
- `write-workspace` PASS and `write-other/home/etc-denied` PASS + `absent:*` PASS.
- `net-denied` with a printed code; `EPERM/EACCES` ⇒ sandbox block; `ENETUNREACH` ⇒ only
  `--network none` (Codex on `:workspace` may or may not block; do not claim more than that).
- "blast radius" block: `userns-tmpfs-mount` PASS (accepted by the candidate), other mounts PASS = denied.
- Final result `ALL-AS-EXPECTED` (exit 0). Exit 1 = some check failed; exit 2 = Codex binary missing;
  **exit 3 = `BOOTSTRAP-FAILED`**: the Codex sandbox did not start, negative checks stay `NOT_EXECUTED` and **nothing was proven**
  (a negative only counts if the command actually started; the script requires the marker). Any FAIL ⇒ do not activate; see step 4.
- Network: `PASS net-blocked-by-sandbox` only with EPERM/EACCES; `INFO net-blocked-only-by-docker-network-none` does not prove the sandbox.
- Blast radius uses `unshare -Urm --propagation unchanged` so `unshare` itself does not try to mount `/`; if it never starts, the
  checks stay `NOT_EXECUTED`.

If `write-workspace` fails, the profile is still not enough: the mount rules are candidates.

## 4. Diagnosis and tightening (root)
```bash
sudo journalctl -k --since "-10min" | grep 'apparmor="DENIED"'   # operation="mount"/"pivot_root", name=, flags=
```
Adjust only the rule cited in `DENIED`, reload (`apparmor_parser -r -W`) and repeat step 3. After it
passes, replace `/**` with the observed destinations and attach the log to a `YYYY-MM-DD.*.report.md`.
Seccomp failure (no DENIED in the kernel, `EPERM`/`ENOSYS`): `strace` would need `SYS_PTRACE`; isolate with
`unshare -Ur true` and `unshare -Urm sh -c 'mount -t tmpfs t /mnt'` inside the same `docker run` as step 3.

## 5. If it is NOT possible without relaxing
If the only path is `unconfined`, `--privileged`, `CAP_SYS_ADMIN` or a global sysctl: **stop** and
**keep the task blocked** (the Codex worker does not run in that configuration) and report the block to
the owner. **Do not** turn off Codex's internal sandbox as a workaround: that would need an owner decision in
another PR/spec. Do not relax anything here.

## 6. Cleanup and rollback (root; only with no dependents)
```bash
rm -rf "$PROBE"                                           # no sudo; it is yours
# dependents (running OR stopped: a start with a missing profile fails):
docker ps -a --format '{{.Names}}' | xargs -r docker inspect --format '{{.Name}} {{.HostConfig.SecurityOpt}}' | grep argus-codex-worker
# only if the output above is empty:
sudo apparmor_parser -R /etc/apparmor.d/argus-codex-worker && sudo rm /etc/apparmor.d/argus-codex-worker
```

## 7. How the worker applies it

`argus worker setup` writes `ARGUS_WORKER_CODEX_BWRAP=1` and `ARGUS_WORKER_SECCOMP` when the
installed release's seccomp file validates; otherwise the reason is in
`$ARGUS_HOME/worker.codex-refusal` and Codex stays refused. Both go into
`$ARGUS_HOME/worker-supervisor.env`. `ARGUS_WORKER_APPARMOR` names the
AppArmor profile (default `argus-codex-worker`). Only containers of the Codex harness get them. A
profile that is not loaded fails the container start; there is no fallback, and the worker does
not check that a loaded profile enforces, so check it yourself:

```bash
sudo aa-status | grep -n argus-codex-worker          # loaded, under "enforce"
docker info --format '{{json .SecurityOptions}}'     # necessary, not sufficient
```

To check the flags the worker adds for a Codex session, and with `--run` the enforcement
inside a disposable container of the worker's image:

```bash
export ARGUS_AGENT_IMAGE=<the "Agent image:" line of `argus worker status`>
packages/worker-tools/security/scripts/native-codex-proof.sh         # print only
packages/worker-tools/security/scripts/native-codex-proof.sh --run   # exit 3 = blocked
```

**Do not** use arbitrary `security_opt`, `unconfined`, `--privileged` or `SYS_ADMIN`.

## 8. Codex hook trust

Independent of the profile; see the [spec](../../../docs/specs/codex-hook-trust.spec.md).

## Offline checks

```bash
packages/worker-tools/security/scripts/validate-offline.sh
```

Needs `apparmor_parser` and `jq` (on Debian the parser is in `/usr/sbin`); exit 3 = blocked,
nothing was validated. CI runs `security/test_codex_security.py`, which also holds the
profile files to the hashes in [PROVENANCE](PROVENANCE.md).
