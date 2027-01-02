---
status: partial
created: 2026-11-01
updated: 2027-01-02
---

# Agent container resource hygiene: OOM priority and CPU count

# 1. Purpose and Scope

Agent session containers run a harness (such as Claude Code or Codex) and the commands it starts inside one cgroup. Two failures follow when that container has
a memory or CPU quota:

1. **The wrong process dies on OOM.** With no swap, the kernel kills the largest
   process, often the harness rather than the build it started. The attempt then
   looks like `session_lost` instead of a tool failure.
2. **Tools oversubscribe the CPU.** `os.cpus()`, `os.cpu_count()` and
   `OMP`-style defaults report every host CPU, so a test runner starts one worker
   per host core inside a quota of two.

This spec defines the two container-side behaviours:

- **OOM priority.** Shell commands the harness runs get `oom_score_adj=500`, so a
  runaway command is the kernel's first victim. The harness keeps its score.
  Claude Code only: Codex's sandbox refuses the write, so its commands keep the score
  Codex started with (3.1).
- **CPU count.** When a session container has a CPU quota, CPU-count defaults
  report the quota instead of the host.

It also records how the OOM classification already on `main`
([failure classes](failure-classes.spec.md) 3.2.1) reads these kills. The
classification is unchanged.

Out of scope: autoscaling pools by memory pressure, per-task resource budgets,
and changing pool requests. Where the quota comes from is set by
[worker launch](worker-launch.spec.md) (`ARGUS_WORKER_CPUS` and
`ARGUS_WORKER_MEMORY`), not here.

# 2. Non-Goals

- No change to the harness's own priority. It stays at `oom_score_adj=0`, so the agent
  survives a command it started and can report
  the kill.
- No capability is added to any container. Raising `oom_score_adj` needs none;
  lowering it would, and this spec never lowers it.
- No CPU limit is invented. Without a quota, nothing changes: no variable is set,
  no preload is loaded, and `os.cpus()` reports the host.
- No change to `nproc` itself. It follows `OMP_NUM_THREADS`, so it reports that value
  where it is set and the scheduler affinity otherwise.
- No new `NODE_OPTIONS` or `PYTHONPATH` that overrides a value the project or the
  user set.

# 3. Decisions Made

## 3.1 OOM priority for harness child commands

- The shim `argus-oom-priority.sh` lives in the agent image (tools layer), not in
  the per-task mount. It is loaded through `BASH_ENV` (non-interactive bash) and
  `CLAUDE_ENV_FILE` (read by Claude Code's command shells). Children inherit the
  score from their parent shell.
- **Raise-only.** The shim reads `/proc/self/oom_score_adj` and writes `500` only
  when the current value is lower. It never writes a lower value and never fails
  the command: a read or write error is a silent no-op.
- The harness process is not a shell child of the shim and keeps `0`.
- **Codex is unsupported.** Its command sandbox (`read-only` and `workspace-write`)
  binds `/proc` read-only, so the write fails with `Read-only file system` and
  commands keep Codex's own score, `0` in a worker session. Argus does not loosen
  the sandbox or wrap its launcher.
- **When a Codex command does run at 500:**
  - Codex itself started at `500`, and the sandbox inherits it. An
    `argus-delegate codex` executor run from a Claude Code command is expected to be
    this case (see Verification boundary). Codex and its commands then share the
    score: the kernel prefers them to a harness at `0`, but the score does not protect
    Codex from its own command.
  - The sandbox is `danger-full-access`, where the write succeeds. Neither the worker
    adapter nor `argus-delegate` ever selects it.

What the CLIs pinned in `deploy/worker-agent/engines/engine-pins.sh` did when a
loopback mock model asked for one shell command:

| Engine | `BASH_ENV` | `CLAUDE_ENV_FILE` | `oom_score_adj` |
| --- | --- | --- | --- |
| Claude Code 2.1.341 | Not read by the command shell, whose stdin is a socket (bash reads `~/.bashrc` instead). Read by non-interactive shells below it. | Read: its text is pasted into the command line, so `BASH_SOURCE` is empty. | 500 for the command, 0 for `claude`. |
| Codex 0.162.1 | Read, with and without the shell snapshot. | Ignored. | 0: the sandbox refuses the write. |

The other engines (Cursor, Agy, Muse) are not wired. An executor started by
`argus-delegate` gets no setting of its own: it inherits the score and the exported
CPU variables of the harness command that ran it.

## 3.2 CPU count matches the quota

- The quota is read from the container's cgroup `cpu.max` (`<quota> <period>`;
  `max` means no quota). `CONTAINER_CPU_LIMIT` is a fallback when the file is
  missing. The count is `max(1, ceil(quota / period))`.
- When there is no quota, nothing is set (section 2).
- With a quota, the shim sets these variables **only if they are unset or empty**, so
  a value the project or the user sets wins:
  - `OMP_NUM_THREADS` and `PYTHON_CPU_COUNT` to the count.
- **Node.** A preload module trims `os.cpus()` to the count. It is loaded with
  `--require` appended to `NODE_OPTIONS`. A project that replaces `NODE_OPTIONS`
  loses the preload in what it starts directly or through `sh`. A later
  non-interactive bash sees it missing, logs one line to stderr so the loss is
  visible, restores it, and the command still runs.
- **Python.** `PYTHON_CPU_COUNT` is honoured only on Python 3.13 and later. For
  older Python a `sitecustomize` on `PYTHONPATH` overrides `os.cpu_count()`.
  `python -S` skips it; that is accepted. Python imports only one `sitecustomize`,
  so the shim's then runs the next one on `sys.path` (the distribution's, a virtual
  environment's or the project's), on every Python version.

## 3.3 Delivery

- The worker's Claude Code and Codex adapters set the variables on every turn, resumed
  ones included, all naming `argus-oom-priority.sh` in the tools layer
  (`/usr/local/lib/argus`): `BASH_ENV` for both, `CLAUDE_ENV_FILE` for Claude Code.
  That shim sources `argus-cpu-count.sh`, from its own directory or, when pasted into
  a command line, from `ARGUS_LIB_DIR` (default `/usr/local/lib/argus`). The CPU shim
  reads the quota inside the container and adds the preload and `sitecustomize` paths
  only when there is one; the worker sets neither `NODE_OPTIONS` nor `PYTHONPATH`.
- **Repository settings cannot remove the variables.** For Claude Code they are in the
  `--settings` `env` beside the API route, which beats the repository's `.claude`
  settings. For Codex, `-c` sets `shell_environment_policy.set.BASH_ENV` and empties
  `include_only`, which would otherwise filter it out; both beat the repository's
  `.codex/config.toml`.
- The shim's own path overrides (`ARGUS_OOM_SCORE_FILE`, `ARGUS_CPU_MAX_FILE`,
  `ARGUS_LIB_DIR`) are not pinned. A Claude Code repository that sets them in its
  settings `env` turns the score or the CPU count off, and an `ARGUS_LIB_DIR` without
  the preload stops `node` from starting.
- A repository's own Codex shell policy (`inherit`, `exclude`) still applies to what it
  inherits. With `inherit = "none"` the command shell loses the CPU variables; a
  non-interactive bash below it reads `BASH_ENV` and sets them again.
- An image without the shim is unaffected: bash and Claude Code skip a missing file.

## 3.4 Classification (unchanged)

- Only the session container's own exit is classified: `OOMKilled` with exit 137, as
  [failure classes](failure-classes.spec.md) 3.2.1 defines. A command the kernel kills
  while the harness survives is not classified; the harness sees the command fail.
- A session's `memory.events` is not read. The merge queue verifier reads the
  `oom_kill` count of its own check containers ([merge queue](merge-queue.spec.md)).
- This spec adds no new fact and no new class. Host-wide kills are not classified.

# 4. Open Questions

## Open items

- OOM priority does not apply to Codex commands (3.1). It needs a Codex release whose
  sandbox allows the write, or a supported way to set the score of a command alone
  before the sandbox starts: raising Codex itself raises both.

# 5. Constraints

- Everything is shell-level and environment-level. No Argus process reads or
  writes another container's cgroup.
- The shim and preload must be safe to source twice and must not print to stdout
  (commands' output is parsed by the harness).
- The CPU count and score never depend on the host. A host with 24 CPUs and a
  quota of 2 reports 2.
- English only in the shim, preload and tests.

# 6. Implementation Consequences

- `deploy/worker-agent/engines/`: `argus-oom-priority.sh`, `argus-cpu-count.sh`,
  `argus-cpu-count.cjs` (Node preload) and `argus-cpu-count-sitecustomize.py` (installed
  as `pycpu/sitecustomize.py`), copied into the agent image by
  `deploy/worker-agent/Dockerfile` and `Dockerfile.tools-layer`.
- Tests: `apps/worker/tests/test_agent_resource_hygiene_shims.py` covers the score
  rule (raise only, never lower, no-op on error), the pasted form, the CPU count from
  `cpu.max` and from the fallback variable, no-quota no-op, set-only-if-unset, the
  `NODE_OPTIONS` append and its log line, and the sitecustomize override and the
  `sitecustomize` it chains to. The adapter
  tests cover the variables and pins on each command line.
- `packages/worker-tools/security/claude_project_settings.py` (CI job `worker-agent`)
  runs the image's real `claude` and fails when a command keeps a score below 500,
  also under repository settings that blank the variables, or when the harness itself
  runs at 500 or more.
- `deploy/worker-agent/engines/probe-resource-hygiene.sh` (same job) is the live check.
  In a disposable container of the built image with `--memory 512m --cpus 2` and no
  swap, a stand-in harness holds most of the memory and an unbounded allocation in its
  shell command is OOM-killed while the harness survives at `0`; the command reports
  2 from `os.cpus()`, `os.cpu_count()` and `OMP_NUM_THREADS`. A control run
  without the shim must lose the harness instead. The stand-in is not a real harness,
  and the probe covers no Codex behaviour.
- [Docs README](../README.md) links this spec.

## Verification boundary

- Verified with the pinned CLIs against a loopback mock model, inside a running worker
  agent container (AppArmor profile `argus-codex-worker` enforced, CPU quota 2): the
  table in 3.1; Claude Code commands at 500 with the harness at 0; `os.cpus()`,
  `os.cpu_count()` and `OMP_NUM_THREADS` report 2 for both engines on first and resumed
  turns under hostile repository settings; Python 3.13.5 honours `PYTHON_CPU_COUNT`.
- Re-checked on 2027-01-02 in a worker agent container (quota 2, Claude Code 2.1.341,
  loopback mock model, Python 3.13.5): the CPU count and set-only-if-unset; Claude Code
  under repository settings that blank the shim variables, set the path overrides
  (3.3) or name a missing shim. The Codex adapter was covered by its tests only, and
  the chained `sitecustomize` by its test, not by a rebuilt image.
- Verified on 2027-01-02 in a running Claude Code agent session (CPU quota 2, 24 host
  CPUs): the harness at 0 and its command shells at 500; `os.cpus()`, `os.cpu_count()`
  and `OMP_NUM_THREADS` report 2, against 24 without the shim variables.
- Verified on 2027-01-02 with Codex 0.162.1 and a loopback mock model, `read-only` and
  `workspace-write`: commands at 0 from a Codex started at 0, and at 500 from one
  started at 500. With `codex sandbox`, the write succeeds under `danger-full-access`.
- Not verified: a live Codex model session; an `argus-delegate codex` run itself (the
  inheritance it relies on is the case above); any production node.
