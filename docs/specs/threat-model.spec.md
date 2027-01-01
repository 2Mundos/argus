---
status: draft
created: 2027-01-01
updated: 2027-01-01
---

# Threat model

# 1. Purpose and Scope

One page that says whom Argus trusts, with what, and which risks remain. The mechanisms
live in the specs linked here; when they disagree with this page, they win and this page
is fixed. `SECURITY.md` links here once this spec is accepted.

# 2. Non-Goals

- Multi-tenant isolation. An install serves one trusted team.
- Protecting Argus from its own admins or from root on its host.
- Proof that a model resists prompt injection. Argus limits what a misled agent can
  reach; it does not claim the agent cannot be misled.

# 3. Decisions Made

## 3.1 Who is trusted

| Actor | Trusted with | Not trusted with |
| --- | --- | --- |
| Admin token | Everything, including accounts, pools and launching workers | |
| Orchestrator token | Creating, editing and cancelling any task, steering, and answering `orchestrator` and `any` decisions | `human` decisions, account and pool definitions |
| Worker token | The tasks it has leased, and subtasks of a task it holds | Other tasks, other projects' data, starting its own subtasks |
| Supervisor token | Syncing one pool | Anything else |
| Task text, repository content, logs, artifacts, knowledge pages | Nothing: they are data | Giving instructions or authority |

Scopes: [worker lifecycle](worker-lifecycle.spec.md) 3.6 and [worker read
scope](worker-read-scope.spec.md).

## 3.2 Boundaries

| Boundary | What enforces it |
| --- | --- |
| Network to Argus | Bearer tokens on every route except health and registration; MCP host and origin checks ([security hardening](security-hardening.spec.md)) |
| Task text to worker | Length-framed data, and human approval of worker-created subtasks ([prompt-data isolation](prompt-data-isolation.spec.md)) |
| Worker to credentials | Lease-scoped proxy tokens that stop working when the lease ends ([credential proxy](credential-proxy.spec.md)) |
| Worker to network | Nothing. Session containers join Docker's default bridge with open outbound access, and can reach the internet, Argus and whatever listens on the bridge. The proxy limits credentials, not destinations |
| Worker to host | The session container ([native worker](native-worker.spec.md)). The [command guard](command-guard.spec.md) prevents accidents and is not a boundary |
| Worker result to `main` | Independent review and the merge queue, which does not accept the author's own test results ([pre-merge review](pre-merge-independent-review.spec.md), [merge queue](merge-queue.spec.md)) |
| Built-in orchestrator to host | It has no shell, filesystem or network tool ([built-in orchestrator](builtin-orchestrator.spec.md) 3.12) |

## 3.3 What remains

- **The Docker socket is root on its host.** Local Docker pools mount it into the Argus
  container. A flaw in Argus then reaches the host.
- **A worker can misuse what it holds.** Until its lease ends, a misled worker can push
  to its leased repository, spend its leased account, and send anything it can read to
  any host.
- **The orchestrator reads untrusted text and holds wide authority.** It can be misled
  into creating, steering or accepting work. With `delivery.auto_merge` on, a `pr_merged`
  task it creates may merge. With it off, the task can still carry its own grant
  ([orchestrator merge grants](../drafts/2027-01-01.orchestrator-merge-grants.draft.md),
  deferred).
- **The Codex sandbox profile is unproven** at runtime
  ([Codex sandbox profile](codex-sandbox-profile.spec.md)).
- **Releases trust third-party actions by tag** until [workflow
  security](workflow-security.spec.md) is built.

# 4. Open Questions

- Whether session containers should have an outbound allow-list. Open access is how the
  worker runs today (`build_run_args` in `apps/worker/src/argus_worker/runner.py` sets no
  network), not a recorded decision.
- Whether to state a supported exposure, such as private network only or behind a TLS
  proxy.

# 5. Constraints

- This page adds no mechanism and repeats no detail a linked spec owns.
- A PR that moves a boundary or adds a credential, token scope or privileged mount
  updates this page.

# 6. Implementation Consequences

- On acceptance: record the decision on outbound access, link this page from `SECURITY.md` and the
  README's Docker socket note, and set the status to `implemented`.

## Verification boundary

- Commands: `python3 scripts/check_specs.py`, `python3 scripts/validate_docs.py`.
- Verified: each row was written from the linked spec's text on 2027-01-01. The network row
  comes from the worker's code and two running containers on a live install (`bridge`, all
  capabilities dropped, read-only root, not privileged).
- Not verified: no penetration test. The enforcing code was not re-audited for this page.
