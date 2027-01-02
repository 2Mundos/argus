---
status: partial
created: 2026-12-23
updated: 2027-01-02
---

# Merge queue: verify the merged result, then land it

# 1. Purpose and Scope

A pull request is checked today by the forge's CI on its own branch. That has two
problems when many agents deliver in parallel:

- **It is slow.** A forge runner with few job slots makes every overlapping PR wait, and
  the wait grows with the number of agents.
- **It can check the wrong tree.** GitHub `pull_request` workflows, including this
  repository's Quality workflow (`actions/checkout` on that event), test a synthetic
  merge of the PR into `base` at CI time. That merge goes stale when `base` moves,
  and branch protection that accepts an outdated result lets two green PRs break the
  base together.

This spec adds an optional queue per project. Argus merges each queued PR with the
current base in a clean container, runs the project's checks on that result and, in
the last phase, lands exactly the tree it tested.

In scope: the setting, which PRs enter, the candidate, the verifier, verdicts, the
evidence shadow must give, landing, and the fallback when Argus is down.

The queue is built in phases. **Shadow** (3.1 to 3.7) writes nothing to the forge and
decides nothing. **Land** (3.8) needs the evidence of 3.7 first. The first project
to run in shadow is `radar`.

# 2. Non-Goals

- Replacing git, the forge or the PR. The forge keeps history and the discussion.
- Skipping verification. A PR that lands through the queue skips the forge's
  *runners*, not the checks.
- Accepting a worker's own test results as evidence. The author is the party under
  verification.
- Replacing [independent review](pre-merge-independent-review.spec.md). A review and
  a test run catch different faults. Whether a project needs a review is its own setting;
  landing asks for the one that is on (3.2).
- Batching, speculative or parallel candidates. At about 20 merges a day and a few
  minutes each, one at a time is enough.
- Releases, image builds and deployments. They still run from the base branch.
- Forge webhooks or a required external service ([single-node](single-node.spec.md)).
- Landing `pr_green` task PRs or PRs that no Argus task owns, in `land` v1 (3.2).
- Running Docker-dependent CI jobs in the verifier (3.4, 3.7).
- Scoring the queue against the forge's CI (3.7).

# 3. Decisions Made

## 3.1 Setting

Key `delivery.merge_queue`, scope `project`, admin only:

```json
{
  "mode": "off",
  "base": "main",
  "merge_style": "squash",
  "forge_checks": ["python", "node"],
  "approvers": ["alice"],
  "checks": [
    { "name": "python", "command": "make queue-python", "timeout_s": 1200 },
    { "name": "frontend", "command": "make queue-frontend", "timeout_s": 900 }
  ],
  "resources": { "cpus": 8, "memory_mb": 16384, "disk_mb": 20480 }
}
```

- `mode`: `off` (default), `shadow` or `land`. `land` is turned on by an act of its
  own, not by writing the setting (3.8).
  `off` keeps an incomplete configuration; `shadow` needs `base`, `forge_checks`,
  `checks` and `resources`. Any mode can return to `off` at any
  time. In-flight verification is cancelled, its container is removed, and queued
  entries close as `cancelled`, at the queue's next pass.
- `merge_style`: `merge` or `squash`. Required before `land`. No project merge style
  exists in code today: `argus-task merge` (`packages/worker-tools/argus-task.mjs`)
  still accepts `merge`, `squash` or `rebase` per call. In `land` the setting decides,
  and `rebase` is not possible (3.8).
- `forge_checks`: the admin list of the forge check names that the queue's checks
  replace. The queue view shows their result next to the verdict for a person to read;
  nothing is computed from it. In `land` nothing waits for them, and the forge may skip
  them (3.8).
  Required before `shadow` or `land`.
- `approvers`: forge logins whose `APPROVED` review of the exact head counts as a
  permitted person's approval where the project has a review on (3.2). The PR author is never on this list for their
  own PR.
- `checks`: 1 to 20, run in order in one container. Each has a unique name and a
  required timeout: a hang is a failure, never a wait. The first failure ends the run.
- `resources`: required, with no default. The verifier shares the node with Argus and its
  workers. `cpus` and `memory_mb` are limits of each container. `disk_mb` bounds the
  entry's volume: it is measured every 15 s and after every step, and an entry over it is an
  `infra_error`. Writes may pass the limit until the next measurement. It stops a runaway, not a
  hostile check.
- The setting lives in Argus, not in the repository, for the reason
  [review policy](review-policy.spec.md) 2 gives: a worker must not be able to edit
  the rules it is checked by.

The commands above are examples. The project's own command decides which checks a change
needs.

## 3.2 Which PRs enter

A project's PRs also come from people and from agents outside Argus. Shadow therefore
observes every eligible PR. Land v1 lands only `pr_merged` task PRs.

A PR is eligible when it is open, not a draft, against `base`, and not from a fork.
`PrChecker.list_open` (`tasks/delivery.py`) reads the draft flag and compares the head's
repository with the base's (`repo_id` on Gitea, `repo.id` on GitHub); a head whose
repository the forge does not name counts as a fork. PRs from forks keep the forge's full CI and a person's merge.

- **Shadow:** every eligible PR enters as soon as Argus sees its head, without
  waiting for the forge. There is no approval requirement, so that the
  evidence (3.7) comes from every PR, including `pr_green` task PRs and PRs no task
  owns. Workers and people still merge as they do today.
- **Land:** the PR of a `pr_merged` task enters where it would be merged today (3.8): on
  the approval of its exact head when `review.independent` is on, else when its worker
  asks. Until then its code is still changing and a run would be wasted. Every other
  eligible PR enters on sight as in shadow and gets a verdict, but the queue never merges
  it: a person does.

**Approval in `land`.** The queue asks for the review the project has turned on
(`review.independent`):

- It is on: the exact PR and full 40-character head SHA needs `review.independent_passed`,
  `review.policy_skipped`, or a permitted person's forge approval (below). A waiver is not
  approval. A head in the `human` tier ([review policy](review-policy.spec.md)) is never
  landed. It enters for verification alone so a person can merge it with the required
  status. `radar` requires independent review by another model (decided 2026-12-29).
- It is `off`: none. The passed checks decide, as `merge_gate_status`
  (`apps/api/src/argus_api/tasks/independent_review/settlement.py`) already lets a worker
  merge today. Nobody but the author has then approved the code; a project that wants more
  turns the review on (decided 2026-12-29).

For landing, the [task delivery reader](task-delivery.spec.md) pages through all
reviews and keeps the latest decisive review per login. A person's approval counts
only when its state is `APPROVED`, its `commit_id` equals the full head SHA, and
the reviewer is in `approvers` and did not author the PR.

An eligible forge approval can initiate dispatch without a model approval. It can
satisfy an automatic prompt for a missing or failed reviewer. It never supersedes an
active reviewer, a human-tier decision, an explicit request for manual review or a
repair. The queue checks the approval again before each merge call. Only a confirmed
landing can carry that approval into acceptance. Worker merges still need their own grant.

Argus finds PRs by polling, with the project's forge integration and the read budgets
of [task delivery](task-delivery.spec.md) 3.2. The queue loop lists open PRs at most
once per `merge_supersede_interval_s` (60 s today; 0 turns the loop off) and stays
inside those budgets. A list that was not read in full, or has a malformed
item, changes no entry. The entries of a project without a repository, or whose setting
this version cannot read, close as `cancelled`; other projects go on.

An entry is keyed by project, PR and head SHA. A new head cancels the older entry and
starts again. A cancelled head may enter again, at the end of the queue: a reopened PR,
or a queue switched back on. A closed PR cancels its entry, with one exception in shadow:
when the head being verified is merged into `base` after its verification started, the
verification goes on and its verdict counts (3.7). Workers often merge within minutes, and
the verdict still says what the queue would have done. An entry that was only waiting is
cancelled, because `base` then already has the change. Order is first in, first out. When `base` moves and an entry is
verified again, it keeps its original place. One entry per project is verified at a
time, and the node runs at most one verification at a time across projects.

## 3.3 Candidate

The verifier fetches `base` and the PR head and merges them locally. The entry records
`base_sha`, `head_sha` and the merged result's `tree_sha`. The tree is what matters: a
merge commit and a squash of the same PR on the same base have the same tree, so the
queue works with `merge` or `squash`.

- The PR branch is never rebased or pushed to, so an approval of its exact head stays
  valid.
- A merge conflict ends the entry as `conflict` without running a check. The reason names
  the files that conflict, at most 20 of them.

## 3.4 Verifier

The verifier runs on the Argus node, on the Docker daemon that builds the project's
[runtime image](project-runtime.spec.md) (`merge_queue_verifier.py`). It uses the newest
`ready` build of the project's current recipe, and asks the daemon whether that image is
still there before an entry starts: a cleanup of the node can remove it while the build
stays recorded. Without an image the entry keeps waiting, says so in its `reason`, and
does not hold up other projects. The queue does not build images; the next worker task of
the project does.

The containers are never reused and are not workers: no model, no agent session, no Argus
token, no provider account. They run as the image's task uid with every capability
dropped, `no-new-privileges` and a read-only root. They have no Docker socket and no
privileged mode, so a check that starts services through Docker cannot run here.

One entry has two Docker volumes, `/work` and, inside it, `/work/repo` for the merged
tree, and three containers that use them one after the other. Nothing is bind-mounted
from the host: Argus may run in a container itself. A one-shot root container with only `CAP_CHOWN` and no network first hands the
volumes to the task uid.

1. **Checkout**, with network and the queue's checkout credential. It fetches and merges
   and runs nothing of the PR's. The project's forge integration defaults to `read_write`
   ([forge integrations](forge-integrations.spec.md) 3.2) and is the token workers
   receive, so checkout does not use it.
2. **Dependencies**, only for the ecosystems the runtime declares (`uv`, `pnpm`), with
   network and no credential. It fills a store on the entry's own volume with the commands
   of the [dependency cache](dependency-cache.spec.md) 3.6, including its declared `uvx`
   tools, in a copy of the tree. A build
   backend of the PR can run here **with network**, as it can when a worker prepares the
   same project. The merged tree is mounted read-only here, so what is tested is what was
   merged. A required ecosystem that fails is an `infra_error`, also when the PR caused it
   with a lockfile that does not match its manifest; the entry's `reason` has the output.
3. **Checks**, with no network at all: no host, no other container, no internal service.
   Installs run offline from that store. The declared test services start once, before the
   first check. Checks run code from the PR, so they receive no secret. A check that needs
   one, such as a paid model evaluation, or a Docker socket, stays on the forge and is not
   part of the queue's verdict.

**Checkout credential.** `PUT /projects/{slug}/merge-queue/checkout-credential`
(`{token, username?}`, admin only) stores a read-only forge token in the secret store,
bound to the host of the project's repository; `GET` says whether one is set and `DELETE`
removes it. Neither returns the token, no worker route does, and an instance export does
not carry it. Argus does not check that the token is read-only. It reaches the checkout
over stdin, so it is in no container argument, environment or file, and it is gone before
the merge. Without one the checkout is anonymous, which is enough for a public repository.

A command such as `make` reads files the PR can change, as the forge's CI does. A PR
that changes the check definitions can therefore weaken its own verification. The
project lists those paths under the `human` tier of its review policy: typically the
`Makefile`, the CI directory, `conftest.py` and the test configuration. `review.policy`
applies only while `review.independent` is on
(`apps/api/src/argus_api/settings/registry.py`,
[review policy](review-policy.spec.md) 2). Argus cannot know every such path. It only sees
whether an enforced policy sends anything to a person; without one, turning `land` on needs
a recorded reason (3.7).

The verifier does not use the workers' dependency store: that store belongs to the worker
process and Argus cannot read it. Every entry downloads into its own volume, so one PR
cannot poison another; the cost is a cold download per entry.

## 3.5 Verdicts

| Verdict | Meaning | Counts against the PR |
| --- | --- | --- |
| `passed` | every check exited 0 | no |
| `failed` | a check exited non-zero | yes |
| `timed_out` | a check passed its timeout | yes |
| `conflict` | the head does not merge into the base | yes |
| `infra_error` | no trustworthy result: image, checkout, dependencies, test services, disk, out of memory, lost container or restart | no |
| `cancelled` | new head, closed PR (except 3.2) or `mode` changed | no |

`infra_error` is retried once and then shown to an operator. A restart does not use
the retry: an entry interrupted by one starts again without it, at most 3 times in a
row before it is shown to an operator. It is never reported as
`passed` or `failed`. A failed check is not retried: hiding a flaky test would make
the verdict worthless.

In `land`, a PR whose entry is shown to an operator after `infra_error` stays open
and unmerged. An operator retries the entry or merges on the forge after a full CI
run. The queue does not retry on its own after that.

Each entry keeps the exit code, duration and a bounded log tail per check. The full log
of each check is a file of the queue entry, `merge-queue-logs/<entry>/<check>.log` in the
data directory: its last 4 MiB, for the newest 200 entries of the node; the route
returns the tail for older ones. The `infra_error` retry replaces the logs of the attempt
before it, and a log that cannot be written does not change the
verdict. An admin reads one at
`GET /api/projects/{slug}/merge-queue/entries/{entry_id}/logs/{check}`; the entry's
id is in its events. An instance export does not carry the logs. They are not rows in
`artifacts`: that table requires `task_id` (`0005_kinds_progress_artifacts.sql`), and
shadow also observes PRs that have no task. A task's queue view may still point at the
same files. PR output is untrusted text wherever it is shown to a model.

## 3.6 State

One table, `merge_queue_entries`, holds the entries; its `id` is the queue order. The
queue is one asyncio loop in the Argus process (`merge_queue`,
[operations](operations.spec.md) 3.3). Git, Docker and forge calls happen outside write
transactions. Containers and volumes carry a label of this Argus and are removed after
every verification, and after a restart that interrupted one; the entry then waits again
(3.5). Each change records a `merge_queue.entered`, `merge_queue.started`,
`merge_queue.requeued` or `merge_queue.finished` event on the project.

Surfaces, all from `merge_queue_view.py`:

- **Queue view:** the project's Merge queue tab (`#projects/<slug>/merge-queue`) shows the
  running and waiting entries, the finished ones with each check, its log and its cause,
  and the evidence of 3.7. A task shows the newest entry of its pull request.
- **REST:** `GET /api/projects/{slug}/merge-queue` (managers; finished entries are paged),
  `GET /api/tasks/{task_id}/merge-queue`, and for an admin `POST .../entries/{id}/cancel`,
  `POST .../entries/{id}/retry` and `PUT .../entries/{id}/cause`.
- **Status bar:** the dashboard's [live status bar](live-work.spec.md) (3.4) lists
  enabled projects with halted queues first. Expand the bar on phones to see
  all projects. Each fact links to its queue view and shows a halt, the
  pull request being verified and for how long, how many wait, or idle. In `land` it also
  counts the `pr_merged` tasks that wait for their merge while their pull request is not in
  the queue. A task is there for a moment after its approval, or while a person has to merge;
  one that stays is stuck, which an empty queue alone would hide.
- **REST:** `GET /api/merge-queues` (managers) returns those facts for every project whose
  queue is on.
- **MCP:** `get_merge_queue` (managers) reads the same page with the newest 10 finished
  entries. Acting on an entry is an admin's, not the orchestrator's.

**Cancel** takes a waiting or running entry out; a running verification stops at the next
poll. That head enters again only by a retry, while a new head enters as usual. An entry
the queue cancelled by itself enters again when its PR is eligible.

**Retry** verifies the head of a finished entry again as a new entry at the end of the
queue. The old entry keeps its verdict, cause and logs, so a retry never removes evidence.
Only the newest entry of a PR can be retried, and only while the queue is on.

Each action is an event with the operator as its actor (`merge_queue.finished`,
`merge_queue.entered` or `merge_queue.cause_set`).

## 3.7 Shadow evidence

Shadow has to show that the queue rejects bad changes, that its rejections are right and
that it runs reliably. The evidence comes from the queue's own runs. The forge's CI is
not the yardstick: its runners fail for reasons of their own, so a disagreement says
little about the queue. On `radar`, 14 of 17 recent `python-test` jobs on one forge
runner failed, at least one of them on a full disk, against 1 of 7 on another
(2026-12-29).

An operator records a cause for every `failed`, `timed_out` and `conflict` entry: the
PR, a bad combination with the base, a flaky test, or the verifier. The queue view (3.6)
shows the causes, the run times and the share of `infra_error`. An entry stores a digest of
the `checks` it ran, so changing a command, a timeout or the list starts the count of
verified entries again.

This does not measure what the queue misses on ordinary PRs. The known-bad PRs below
cover the kinds of fault they contain. In `land`, the nightly full run on `base` (3.8)
covers the rest, on a runner that works: a failure there that the queue let through is
treated as a fault of the queue's checks.

Docker-dependent jobs stay on forge CI. The verifier has no Docker socket, so jobs
such as Argus Quality `image`, `companion-images`, `tools-layer`, `worker-agent` and
`docker-integration` cannot run there. The first shadow project is `radar`.

**Leaving shadow** needs all of these:

- the project's test suite is one of the queue's `checks`;
- an operator opens known-bad PRs on purpose and the queue rejects every one for the
  right reason: at least a failing test, a broken migration where the project has them,
  a merge conflict, and a PR that passes alone but fails merged with the current base;
- at least 20 entries verified with the checks that `land` will use, every rejection
  among the last 20 has a recorded cause, and none of those causes is the verifier;
- fewer than 5% `infra_error` over the last 50 entries, or over all of them while there
  are fewer;
- a person turns `land` on. Argus never promotes itself.

Argus can count only the last two before that; the test suite and the known-bad PRs are for
the person to judge. When the counts are not met, or no enforced review policy guards the
files the checks read (3.4), turning `land` on needs a reason. Argus lists what is unmet and
records it with the operator and the reason in the `merge_queue.landing_on` event. It does
not refuse. A human decides.

## 3.8 Land

Not to be turned on before 3.7 is met, or before a recorded override (3.7).

**Asking for the merge.** A request names the exact PR and head, and needs the task's merge
authorization (`readiness.decide_merge`). The same head asked again is the same entry; a
new head needs a new request. The merge gate (`readiness.pr_gate`) looks at neither the
`forge_checks` nor the queue's own status, which exists only after the queue was asked. Every
other check on the head and the forge's agentic review still come first. Before
each merge attempt the queue repeats that gate from a fresh read,
including outstanding change requests and the latest agentic comment for the full head.
Findings always block. A required agentic review must report zero findings. An incomplete
read cannot authorize a merge. The task must still be in review for that PR, without a
pending decision or repair. The names in `forge_checks` are the forge's own,
character for character.

- **With independent review on**, `delivery_dispatch.dispatch_merge` asks right after the
  approval, instead of requeueing a worker only to merge, and records
  `review.merge_queued {pr, head_sha, entry_id}` on the task, which waits `awaiting_forge`. A
  PR against another branch than `base`, or a request the queue refuses, is recorded as
  `review.merge_resume_blocked` and nobody merges it for the task. On `failed`, `timed_out` or `conflict` the [PR steward](pr-steward.spec.md) takes it with
  the check and the end of its log: a repair when `review.independent.max_repairs` allows
  one, else a decision. A repaired head is reviewed again before it is queued again.
- **With it off**, `argus-task merge` keeps its gates and, as its last step, asks Argus
  instead of calling the forge. It then waits for the result as it waits for CI today. On a
  rejection the worker gets the check and its log, fixes the PR, pushes and asks again; if
  that worker is gone, the PR goes to the steward.

After a landing the settle path (`settle_or_wait`, `forge_verdict`) sees the PR merged and
accepts the task or leaves it for acceptance, as today. The queue never accepts a task.
A request that ends in `infra_error` is an inbox item until an admin verifies it again.

**Landing.** At most one entry lands at a time.

- On `passed`, Argus reads the forge again. The PR must still be open at `head_sha`, from
  this repository, with its approval (3.2), and `base` must still be at `base_sha`. If the
  base moved, or the queue's `base` or `checks` changed since the entry started, the entry is
  verified again and keeps its FIFO place. The mode that counts is the one at the end of the
  verification, so an entry that started in `shadow` can land.
- Argus then merges through the forge's API in `merge_style`, pinned to `head_sha`, and
  reads the new `base` commit back. Its first parent must be `base_sha` and its tree must
  be `tree_sha`. `rebase` is excluded: for a multi-commit PR the rebase tip's first parent
  is the previous replayed commit, not `base_sha`, so the read-back cannot bind the landed
  commit to the tested base.
- Argus stores that it is about to merge before it calls the forge, and reads the PR and
  `base` back after every call, whatever the call answered. So a timeout or a restart never
  merges twice. A merged PR whose read-back matches has landed; one that does not match
  halts the queue. A PR still open at the same head and base is sent once more, if all that the
  first call needed still holds, then halts it. The calls are counted in the entry before
  each one, so a restart does not start the count again. One that was closed or got a new
  head leaves the queue: nothing was merged.
- While the forge does not answer the read-back, the entry stays and each poll asks again.
  The node verifies nothing else until it knows.
- The forge pins the head but not the base, so a person's push can land in between.
  The read-back only **detects** that, after the merge, and halts the queue. Detecting is
  enough (decided 2026-12-29): only people can cause it, and restricting pushes and merges
  on `base` keeps it rare.

**Halting.** A halted queue lands nothing. Entries whose merge was asked for wait at their
place; the others are still verified. The halt is stored with its reason, survives a
restart, is an inbox item and shows on the queue view. An admin resumes it there or with
`POST /projects/{slug}/merge-queue/resume`. Argus never resumes by itself.

**Stopping.** Setting `mode` back to `shadow` ends landing: the mode is read again right
before each merge call and before the status, so only a call already sent can still land. Open requests end, and
their tasks merge through a worker as they do in shadow, also when the approval already had
a worker attempt before that request.

**Tasks approved before landing was turned on.** In `shadow` an approval wakes a worker for
one merge attempt ([pre-merge review](pre-merge-independent-review.spec.md) 3.6). That
attempt does not count against the queue:

- **It ended without merging.** The task waits with the review decision
  `merge_attempt_ended`. The settle sweep asks the queue under the conditions above and
  withdraws the decision once the queue has the request. The decision stays, for someone to
  answer, when the queue refuses, when it already rejected this head or an operator took it
  out, or when the head moved. Any other open decision or question, a `human` tier head, or
  a repair that left the head as it was keeps the queue from being asked.
- **It is still running.** The proxy refuses its merge (below), and `argus-task merge` ends
  with `merge_queue_only`: complete the task with the PR open. That completion asks the
  queue at once; if the queue does not take the PR, it opens `merge_attempt_ended`.
- **It already asked a question** about the refused merge. Argus does not answer a worker's
  question. It stays in the inbox, and the way out is to answer that the task should
  complete with the PR open.

A decision opened by an Argus without the `merge_attempt_ended` payload is not withdrawn: reject it,
and the next attempt takes the path of a running one.

**The only merger.** The rules above live in Argus's own tools, and a worker can call the
forge without them. The [credential proxy](credential-proxy.spec.md) (3.3) is where it is
enforced. While `land` is on, for this project or another one with the same repository:

- a worker's lease may read, push to branches other than `base`, and make only the API
  writes the worker tools need: pull requests, reviews, issues, labels and comments.
- everything else is refused: a merge, a push that updates or deletes `base`, a tag, a file
  written through the API, a change to branch protection. So is a commit status, which
  could stand in for the queue's own.
- the raw forge token is not delivered to a worker, only a proxy lease.

**The landing credential** is a forge token of its own, apart from every project
integration a worker can receive and from the checkout token (3.4). An admin stores and
rotates it per project, like the checkout token, with
`PUT /projects/{slug}/merge-queue/landing-credential`; only the queue loop reads it. It may
belong to the same forge account as the workers' token, because the proxy, not the
account, keeps workers from merging.

| Forge | What the token needs | Why |
| --- | --- | --- |
| Gitea | `write:repository` | read the PR, its reviews, statuses and `base`; post the status; merge |
| Gitea | `read:issue` | read the PR's comments, which Gitea serves as issue comments |
| GitHub, classic | `repo` | all of the above |
| GitHub, fine-grained | write on Contents and Commit statuses, read on Pull requests and Issues | the same |

Before it is stored, Argus reads the repository, its pull requests and its issue comments
with it. A read that fails, or an account that may not push, refuses the token
(`landing_token_refused`) with the request and the forge's answer, and the stored one
stays. So a forge that is down refuses it too. What the token may write is not checked: only
a write would show it. The GitHub rows are not verified on a live repository.

When a forge call fails before or after a merge, the entry's `reason` names the request
and the forge's answer, and the log has the same line.

**The queue's status.** Argus posts the commit status `argus/merge-queue` on the head of
every PR it verifies, with the landing credential. The forge requires that status on `base`
in place of `forge_checks`; an admin makes that change on the forge. It comes from PRs that
a person merges too, so they are not left without a required check. A status says the head
passed on the base of that moment; only a landing by the queue guarantees the base.

Before publishing, the queue checks that the entry is still running with the same base
branch and checks. A changed configuration requires another verification. An eligible
open head that finished in shadow is verified again on promotion. If a status write fails,
the queue remembers the unpublished verdict and retries publication on subsequent polls
while that head is still eligible and current. A requested merge still requires a successful
status write. A write already sent can finish after cancellation.

**Forge CI** may then skip the `forge_checks` jobs on pull requests. A nightly full run on
`base` stays on the forge, as an independent check of the queue. Docker-dependent jobs stay
on the forge for every PR.

**When Argus is down**, nothing lands through it and nothing is lost. A person who may
override the branch protection merges after the forge's full CI, so that path is kept and
exercised, not only documented.

**Turning it on.** `POST /projects/{slug}/merge-queue/landing` (`{reason?}`, admin only), or
the Landing card of the queue view. `GET` lists what is `missing` and what is `unmet` (3.7),
and `DELETE` goes back to `shadow`. It is refused while anything is missing:

- the queue runs in `shadow`, with a `merge_style`;
- a landing credential is stored for the repository's host;
- this Argus has the credential proxy on. A worker pool that does not use it is still not
  given the forge token of a landing repository;
- `review.independent` is on, until a worker can ask the queue itself (section 6, step 6).

Argus does not check the forge's branch protection: requiring `argus/merge-queue` there
instead of the `forge_checks` is the operator's step.

Writing the setting cannot turn `land` on. While it is on, a write may change anything but
`base` and `checks`, which the evidence is about; those need `shadow` first. An imported
instance comes up in `shadow`, because an export does not carry the credential. There is no
MCP tool for the switch: it is an admin's act, not the orchestrator's.

**Argus writes to the forge here for the first time.** Pre-merge 3.6 ("Argus never
merges"), PR steward 2 and [task delivery process](task-delivery-process.spec.md) change in
the PRs that build it.

# 4. Open Questions

1. How long are entries kept? Their logs are bounded (3.5).

Resolved: the verifier runs on the Argus node (decided 2026-12-28); shadow shows whether
the node has room for it. Docker-dependent CI jobs cannot run in the verifier (no Docker
socket) and stay on forge CI; `radar` is the first shadow project. Land v1 does not land PRs
that Argus did not create. Shadow is judged by the queue's own runs, not by agreement
with the forge's CI (decided 2026-12-29, 3.7). Gitea cannot restrict who posts a required
status (read in the 28.5.0 source, 2026-12-29): anyone who can write code may post one, and
branch protection matches it by name only. The merge restriction alone carries the guarantee
there. `radar`'s workers use an owner's account, which may merge, and keep it (decided
2026-12-29): the credential proxy refuses their merges instead (3.8). A permitted person's approval is an
`approvers` login with an `APPROVED` review of the exact head, and the author may not give it.

# 5. Constraints

- Off by default, with no required external service and no second scheduler.
- Checks run under CPU, memory, disk and time limits (3.1). A verification never starts
  while the API disk guard (`apps/api/src/argus_api/disk_guard.py`,
  [operations](operations.spec.md) 3.5) has claim admission `refused`.
- The verifier has no Docker socket and no privileged mode. During checks it has no
  outbound network, including internal services and the Docker bridge.
- A result is bound to its base, head and tree SHA. It is never reused for another.
- At most one verification runs on the node at a time. Forge polling stays inside
  the budgets of [task delivery](task-delivery.spec.md) 3.2.

# 6. Implementation Consequences

Suggested order, each its own PR:

1. The setting, the table and the loop, with a fake verifier.
2. The verifier container and one real project check.
3. The queue view, with the recorded causes of 3.7; `radar` runs in shadow meanwhile.
4. Landing: the request, the merge with its read-back, halt and resume, the landing
   credential and the status, with a fake forge. The setting still refuses `land`.
5. The request after an approval (`dispatch_merge`), and the steward for a rejection.
6. The request of a worker without a review (`argus-task merge`). The tool only talks to the
   forge today, so it needs a way to ask Argus.
7. Turning `land` on, with the evidence check and its override; then `radar`.

The verifier is a container that is not an agent session. It reuses the project's built
image and the Docker client of `runtime/docker.py`.

## Open items

Built: steps 1 to 5 and 7 above. No project lands yet. With `shadow` on, PRs enter and are verified, and each entry
gets a verdict. `radar` runs in shadow since 2026-12-29, with its test suite among the
checks. On 2026-12-29 it rejected the four known-bad PRs of 3.7, each for the right reason.
The credential proxy rule of 3.8 is built too, and has no effect until a project lands.

By the end of 2026-12-29 `radar` had 21 entries verified with its current checks and no
`infra_error` in 27 runs. Of 12 PRs that were verified and then merged by workers, 10 landed
exactly the tree the queue had tested, by merge and by squash. The other two are what `land`
is for: one was merged after `base` had moved, the other with a newer head whose
verification had not finished.

- The result of the `forge_checks` next to the verdict in the queue view (3.1).
- A dashboard editor for the setting; it is set through the API or `set_setting`. Only the
  switch to `land` is on the queue view.
- Deciding from shadow evidence whether an out-of-date lockfile should be `failed`
  rather than `infra_error` (3.4).
- Step 6 of section 6. Until then a project needs `review.independent` on to land (3.8).
- In `land` a worker still waits for every check of its PR before it completes the task,
  `forge_checks` included (`argus-task wait ci`).

## Verification boundary

- Commands: `uv run pytest -q -p no:cacheprovider apps/api/tests/test_merge_queue.py
  apps/api/tests/test_merge_queue_land.py
  apps/api/tests/test_merge_queue_verifier.py apps/api/tests/test_settings.py
  apps/api/tests/test_task_delivery.py`
- Verified: with a fake verifier, a fake Docker client and mocked forge responses, which
  PRs enter, their order, cancellation, retries, restarts, the setting's validation, the
  verdicts, and that the token reaches only the checkout's stdin.
- Verified with a fake Gitea behind the real client: what lands and what does not, a merge
  call that is lost, refused or raced by a push, a restart in the middle of one, halt and
  resume, the review and approver rules, what turning `land` on asks for, and the shape
  of GitHub's answers. Also the way
  from an approval through the settle sweep to the landing, and from a rejection to one
  repair and then a decision.
- Verified against a real daemon in the `docker-integration` CI job
  (`make test-docker`, `test_merge_queue_docker.py`), with a small image and a local git
  server: checkout with the token, merge, conflict, no network, no root, timeout, out of
  memory and cleanup.
- Verified on the live node with `radar` on Gitea (2026-12-29, two PRs): the private
  checkout, an offline `uv` install, lint, format, migrations on the test PostgreSQL,
  cancellation on a new head, and cleanup.
- Not verified: `pnpm`, the disk limit on a real daemon, and landing on a live forge (3.8).
