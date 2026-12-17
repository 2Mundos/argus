---
status: implemented
created: 2026-10-29
updated: 2026-12-16
---

# Pool editor

# 1. Purpose and Scope

The dashboard's pool editor edits an existing pool (`PATCH /api/pools/{name}`)
and creates a plain pool (`PUT /api/pools/{name}`). It separates the pool's
top-level `image` from a `worker` pool's task agent image (`worker.agent_image`)
so an operator cannot accidentally swap the two.

This spec defines which settings the editor exposes, where its image choices
come from, and how it handles stale versions and server errors.

# 2. Non-Goals

- No change to authorization: PATCH and PUT stay admin-only, env values stay
  redacted unless `reveal_env` allows it, and server-side route-bind policy
  still runs. The editor adds no credential handling.
- No editing of `target`, `runtime`, `template` or `mode` of an existing pool.
- No editing of `node_selector`, `image_pull_secrets`, `service_account`, or
  `worker` filesystem paths (`workspaces_root`, `checkpoint_dir`,
  `workspace_recovery_dir`). They are preserved, not shown.
- No creation of `worker` pools in this editor: the host launcher owns native
  workers (`argus worker setup`, [native worker](native-worker.spec.md) 3.7,
  decision 2). The Pools view shows them with status and a Remove action whose
  dialog says `argus worker remove` stops the host process.
- No schema migration.
- No use of other pools' agent images as a catalog.

# 3. Decisions Made

## 3.1 Two image roles

| Field | Stored in | Shown when |
| --- | --- | --- |
| Host / worker image | `image` | always |
| Worker agent image | `worker.agent_image` | runtime is `worker` |

Each has its own label and help text saying which one it is. The editor refuses
a save where `image` equals `worker.agent_image`.

## 3.2 Image sources

Choices come only from `GET /api/fleet/templates` (manager scope), for the
pool's own node (`local`, or `docker.host`):

- Plain host images: `Readiness.images` (Argus worker images).
- Plain pools have no verified agent image list.
- `worker` pools edit `worker.agent_image` as an explicit Docker reference.

Authorization of the catalog is unchanged (manager only; a worker token gets
403).

## 3.3 Empty, error and manual states

- **Loading, error, empty, unknown node, Kubernetes target, worker agent role**:
  the field is a text input with a hint saying why there is no list. Error
  offers Retry. Nothing replaces the stored value.
- **Options available**: a select with the options, the stored value (marked
  "current, not in the catalog" when absent) and "Other: type a reference…".
- A changed image is validated as a Docker reference (max 500 characters).
  A stored value that was not changed is never validated or re-sent.

## 3.3a Host/agent role invariant

`worker` pools keep the worker image (`image`) and task agent image
(`worker.agent_image`) distinct: `PoolUpsert` rejects
`image == worker.agent_image` (`invalid_pool` on PATCH merge; request validation
on PUT), and the editor checks the same equality before submitting.

## 3.4 What a save sends

Edit sends **only changed fields** plus `expected_version`.

- `worker` is replaced whole by the API, so the editor sends the stored
  object with `agent_image` replaced, and only when the agent image changed.
  `docker` and `kubernetes` are likewise merged over the stored object.
- `env` is a merge patch: a changed value sets, a removed key is `null`,
  untouched keys are omitted. Redacted values (`***`) are never sent; typing
  `***` for a key with no stored value is a form error.
- A save with no change closes without a request.

## 3.5 Concurrency and errors

- `409 stale_version` keeps the draft and offers "Keep my edits on the latest
  version" (re-base: the user's changed fields win, others take the latest
  values) or "Discard my edits and reload". After either action, each image
  field's control matches the current value (no stale "Other: type a
  reference…" local state from before the rebase).
- `422` validation paths are mapped to the field they belong to and shown next
  to it; unmapped errors show on the form. The draft is kept for every error.

## 3.6 Create

Create supports `plain` pools only, building the full `PUT` body from the same
fields.

# 4. Open Questions

- Should the API expose the agent images other pools already use as choices?

# 5. Constraints

- Single-node first: no new service; the catalog is computed from settings and
  existing node probes.
- The editor talks only to the API.
- Layout works from 390px wide: single column, labels wrap, no horizontal scroll.

# 6. Implementation Consequences

- `argus_core.fleet`: `Readiness.images`; `fleet/templates.py` fills it; OpenAPI
  and the TS client are regenerated.
- Dashboard: `pools.ts` (form model, validation, `buildPool`, `imageChoices`,
  `poolErrors`), `views/PoolEditor.tsx`, `api.ts` (FastAPI 422 detail arrays).
- Tests: `pools.test.ts`, `views/PoolEditor.test.tsx`, `test_templates.py`.

## Verification boundary

- Commands:
  - `uv run pytest -q -p no:cacheprovider apps/api/tests/test_templates.py`
  - `pnpm --dir apps/dashboard test` (includes `pools.test.ts` and `views/PoolEditor.test.tsx`)
  - `make test` runs the whole Python and Node suite.
- Verified: unit and fake-API level only: pool validation in the API against a test client, and the form model and editor in jsdom tests.
- Not verified: the editor in a real browser from 390 px; a saved pool launching real instances on a node; production.
