---
status: draft
created: 2026-12-23
updated: 2026-12-23
---

# Merge queue: verify the merged result, then land it

# 1. Purpose and Scope

A pull request is checked today by the forge's CI on its own branch. That has two
problems when many agents deliver in parallel:

- **It is slow.** A forge runner with few job slots makes every overlapping PR wait, and
  the wait grows with the number of agents.
- **It can check the wrong tree.** CI that runs on the PR head, with branch protection
  that accepts an outdated branch, lets two green PRs break the base together.

This spec adds an optional queue per project. Argus merges each PR with the current
base in a clean container, runs the project's checks on that result and, in the last
phase, lands exactly the tree it tested.

In scope: the setting, which PRs enter, the candidate, the verifier, verdicts, the
shadow comparison with the forge's CI, landing, and the fallback when Argus is down.

The queue is built in phases. **Shadow** (3.1 to 3.7) writes nothing to the forge and
decides nothing. **Land** (3.8) needs the evidence of 3.7 first.

# 2. Non-Goals

- Replacing git, the forge or the PR. The forge keeps history and the discussion.
- Skipping verification. A PR that lands through the queue skips the forge's
  *runners*, not the checks.
- Accepting a worker's own test results as evidence. The author is the party under
  verification.
- Replacing [independent review](pre-merge-independent-review.spec.md). A review and
  a test run catch different faults; landing needs both.
- Batching, speculative or parallel candidates. At about 20 merges a day and a few
  minutes each, one at a time is enough.
- Releases, image builds and deployments. They still run from the base branch.
- Forge webhooks or a required external service ([single-node](single-node.spec.md)).

# 3. Decisions Made

## 3.1 Setting

Key `delivery.merge_queue`, scope `project`, admin only:

```json
{
  "mode": "off",
  "base": "main",
  "checks": [
    { "name": "python", "command": "make queue-python", "timeout_s": 1200 },
    { "name": "frontend", "command": "make queue-frontend", "timeout_s": 900 }
  ],
  "resources": { "cpus": 8, "memory_mb": 16384 }
}
```

- `mode`: `off` (default), `shadow` or `land`. Any mode can return to `off` at any
  time; queued entries are then closed as `cancelled`.
- `checks`: 1 to 20, run in order in one container. Each has a unique name and a
  required timeout: a hang is a failure, never a wait. The first failure ends the run.
- `resources`: required, with no default. The verifier may share a machine with Argus and its workers.
- The setting lives in Argus, not in the repository, for the reason
  [review policy](review-policy.spec.md) 2 gives: a worker must not be able to edit
  the rules it is checked by.

The commands above are examples. The project's own command decides which checks a change
needs.

## 3.2 Which PRs enter

Every open, non-draft PR against `base` can enter, **whether or not Argus created it**.
A project's PRs also come from people and from agents outside Argus, so a queue for
Argus PRs alone could leave most of the load on the forge.

- **Shadow:** a PR enters as soon as Argus sees its head, without waiting for the
  forge. There is no approval requirement, so that the comparison covers every PR. A
  PR whose forge checks never start is kept and counted as not compared (3.7).
- **Land:** a PR enters when its exact head is approved: by independent review for a
  task's PR (`merge_gate_status`), or by a permitted person's approval on the forge
  for any other PR.

Argus finds PRs by polling, with the project's forge integration and the read budgets
of [task delivery](task-delivery.spec.md) 3.2. PRs from forks never enter; they keep
the forge's full CI and a person's merge, also in `land`. `merge_gate_status` is the
merge-gate result of [pre-merge independent review](pre-merge-independent-review.spec.md);
a "permitted person" is decided by open question 5.

An entry is keyed by project, PR and head SHA. A new head cancels the older entry and
starts again. Order is first in, first out; one entry per project is verified at a time.

## 3.3 Candidate

The verifier fetches `base` and the PR head and merges them locally. The entry records
`base_sha`, `head_sha` and the merged result's `tree_sha`. The tree is what matters: a
merge commit and a squash of the same PR on the same base have the same tree, so the
queue works with the project's own merge style.

- The PR branch is never rebased or pushed to, so an approval of its exact head stays
  valid.
- A merge conflict ends the entry as `conflict` without running a check.

## 3.4 Verifier

The checks run in a new container from the project's verified
[runtime image](project-runtime.spec.md), with its disposable test services. The
container is never reused and is not a worker: no model, no agent session, no Argus
token, no provider account.

It has two steps:

1. **Checkout**, with a read-only forge token and network access.
2. **Checks**, with that token gone. Checks run code from the PR, so they receive no
   secret. A check that needs one, such as a paid model evaluation, stays on the
   forge and is not part of the queue's verdict.

A command such as `make` reads files the PR can change, as the forge's CI does. A PR
that changes the check definitions can therefore weaken its own verification. The
project lists those paths under the `human` tier of its review policy: typically the
`Makefile`, the CI directory, `conftest.py` and the test configuration. `land` refuses to
start while `review.policy` is not enforced, or while its `human` tier lacks the
project's check-definition paths (the `Makefile`, the CI directory, the files the
checks read). Argus cannot know every such path, so this guard is a floor, and an
operator confirms the list when setting `land`.

Dependency caches are mounted read-only
([dependency cache](dependency-cache.spec.md)), so one PR cannot poison another.

## 3.5 Verdicts

| Verdict | Meaning | Counts against the PR |
| --- | --- | --- |
| `passed` | every check exited 0 | no |
| `failed` | a check exited non-zero | yes |
| `timed_out` | a check passed its timeout | yes |
| `conflict` | the head does not merge into the base | yes |
| `infra_error` | no trustworthy result: image, checkout, disk, out of memory, lost container or restart | no |
| `cancelled` | new head, closed PR or `mode` changed | no |

`infra_error` is retried once and then shown to an operator. A restart does not use
the retry: an entry interrupted by one starts again without it, at most 3 times in a
row before it is shown to an operator. It is never reported as
`passed` or `failed`. A failed check is not retried: hiding a flaky test would make
the verdict worthless.

Each entry keeps the exit code, duration and a bounded log tail per check; full logs
are artifacts. PR output is untrusted text wherever it is shown to a model.

## 3.6 State

One new table holds the entries. The queue is one asyncio loop in the Argus process.
Git, Docker and forge calls happen outside write transactions. After a restart, a
container left by an unfinished entry is removed and the entry becomes `infra_error`,
which starts it again.

Surfaces: a queue view per project (waiting, running, recent verdicts), the entry on
the task it belongs to, REST, and a read-only MCP tool. An operator can cancel or
retry an entry.

## 3.7 Shadow comparison

When the forge's checks for the same head finish, the entry records their result and
one class:

| Queue | Forge | Class |
| --- | --- | --- |
| passed | passed | `agree` |
| failed | failed | `agree` |
| passed | failed | `missed`: the queue would have landed a PR the forge rejected |
| failed | passed | `stricter`: a bad combination with the base, a flaky test or a verifier fault |

`timed_out` and `conflict` count as failed here. `infra_error`, `cancelled` and a
forge run that was cancelled or never finished are not compared, and are counted
separately so that they cannot hide.

The comparison uses only the forge jobs that the queue's checks replace, matched by
an admin-set list of forge check names. An operator records a cause for every
`missed` and `stricter` entry. The report shows the classes, their causes, and queue
and run times for both sides.

**Leaving shadow** needs all of these:

- at least 50 compared PRs, of which at least 10 failed on the forge: without real
  failures, agreement proves little. A project with too few real failures stays in
  shadow, or an operator seeds known-bad PRs on purpose;
- no `missed` entry in the last 50 compared PRs, and each earlier one has a fix that
  is itself proven in shadow;
- fewer than 5% `infra_error` over the last 50 entries;
- a person sets `mode` to `land`. Argus never promotes itself.

## 3.8 Land

Not to be built before 3.7 is met.

- On `passed`, Argus reads the forge again. The PR must still be open at `head_sha`
  with its approval, and `base` must still be at `base_sha`. If the base moved, the
  entry is verified again on the new base.
- Argus then merges through the forge's API in the project's merge style, pinned to
  `head_sha`, and reads the new `base` commit back. Its first parent must be `base_sha`
  and its tree must be `tree_sha`. This keeps a linear history where the project squashes, and
  marks the PR as merged, which a direct push may not do.
- The forge pins the head but not the base, so a person's push can land in between.
  The read-back only **detects** that, after the merge: Argus stops the queue, verifies
  the new `base` and tells an operator. `land` therefore detects and halts; it does
  not prevent, unless open question 2 is resolved. Restricting pushes and merges on
  `base` keeps this rare.
- Landing starts with the paths the review policy puts in the `skip` tier, then
  `standard`. The `human` tier always waits for a person.
- On `failed`, `timed_out` or `conflict`, the PR leaves the queue. A task's PR goes to
  the [PR steward](pr-steward.spec.md) with the failing check and log; any other PR
  gets the result as a forge status.
- **Argus writes to the forge here for the first time.** Pre-merge 3.6 ("Argus never
  merges") and PR steward 2 change in the same PR.
- **The landing credential is separate** from every project integration a worker can
  receive. It is stored like other integration secrets, readable only by the queue
  loop, never by a worker or the verifier, and rotated by an admin; its storage and
  rotation are specified in the PR that builds 3.8. Apart from named people, only it may merge into `base` or post the queue's
  required status. If a worker token can post that status, a worker can approve itself.
- **Forge CI** skips the replaced jobs only for PRs the queue will verify. A nightly
  full run on `base` stays on the forge, as an independent check of the queue.
- **When Argus is down**, nothing lands through it and nothing is lost. A person can
  run the forge's full CI on a PR and merge it as today, so that path is kept and
  exercised, not only documented.

# 4. Open Questions

1. Where does the verifier run? A small Argus node may not have room for it next to its
   workers. A separate Docker target may be needed before `land`.
2. Is reading the tree back after the merge enough, or must a moved base be impossible?
   Pushing the tested commit would guarantee it, but needs merge detection turned on
   and tested with squashed PRs.
3. Can Gitea's branch protection restrict who posts a required status? If it cannot,
   the merge restriction alone must carry the guarantee. This blocks `land`: it must be
   answered before 3.8 is built.
4. Can an existing CI job run in the runtime image unchanged? Some catalogue services are
   still gaps, and a job that starts its services through Docker cannot do so in the
   verifier.
5. Which forge approval counts for a PR that Argus did not create, and may its author
   give it?
6. How long are entries and logs kept?

# 5. Constraints

- Off by default, with no required external service and no second scheduler.
- Checks run under CPU, memory, disk and time limits, and never while the node is
  under [disk pressure](disk-pressure.spec.md).
- The verifier has no Docker socket and no privileged mode.
- A result is bound to its base, head and tree SHA. It is never reused for another.

# 6. Implementation Consequences

Suggested order, each its own PR:

1. The setting, the table and the loop, with a fake verifier.
2. The verifier container and one real project check. This answers open questions 1 and 4.
3. The comparison, report and queue view; then run one project in shadow.
4. Revisit this spec with the shadow evidence before any work on 3.8.

The verifier needs a run mode the runtime path does not have: a container that is not
an agent session. It should reuse the image build and the container limits of
`fleet/targets.py` rather than add a second Docker path.

## Verification boundary

- Commands: none yet; nothing is built.
- Verified: nothing yet.
- Not verified: everything in 3. In particular, no project check has run in the runtime
  image for this purpose, and Gitea's behaviour in open questions 2 and 3 is untested.
