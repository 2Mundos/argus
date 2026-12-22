---
status: implemented
created: 2026-12-10
updated: 2026-12-22
---

# Instance export and import

# 1. Purpose and Scope

An admin can move an Argus instance: one versioned zip exported from a running
instance and imported into a fresh one (other host, data dir and age key) gives
the same projects, settings, accounts with working credentials, integrations,
pools, routines, knowledge, tasks and history.

This is a logical export. It is not `argus backup`/`argus restore` (an online
copy of the SQLite file for the same install, [launcher](launcher.spec.md)) and
not Litestream (continuous replication, [single-node](single-node.spec.md)).
Neither is changed by it.

Surfaces: `POST /api/admin/export` and `POST /api/admin/import` (admin token
only) and the dashboard section Settings, Instance, "Move this instance".

# 2. Non-Goals

- No CLI command in v1 (curl recipes in 3.9 instead) and no MCP tool: moving an
  instance is an operator act with a passphrase, not something an agent or
  routine should reach.
- No merge into a non-empty instance; no incremental or scheduled export.
- No plaintext secrets mode.
- Admin tokens, the age key, the credential-proxy CA, agents and their tokens,
  leases, runtime instances and builds, quota observations, the project spec
  index cache, checkpoints and workspaces are never exported.

# 3. Decisions Made

## 3.1 Contents (tiers)

`portability/classification.py` assigns every table to one tier; a test fails
when a table in `sqlite_master` has none.

| Tier | Tables | When |
| --- | --- | --- |
| config | projects, project_runtimes, settings, accounts, integrations, pools (not the system pool `orchestrator`), task_kinds, routines, knowledge pages, revisions and proposals, task drafts and their publications | always |
| history | tasks and everything keyed by them (deps, attempts, steers, delivery dispatches, execution routes and selections, model executions, events, usage, decisions, creation keys), conversations, messages, attachments and artifacts rows | unless `history:false` |
| bytes | `task_log`, `task_changes`, artifact and attachment file bytes | `bytes:true` |
| never | the list in 2, `knowledge_fts` (rebuilt on import), `project_spec_index_cache` (rebuilt on the next listing) | never |

With `history:false`, `routines.last_task_id` and `task_drafts.published_task_id`
are exported as null. `bytes:true` needs history.

## 3.2 Zip layout

`manifest.json` (format, `format_version` 1, `schema_version` = `PRAGMA
user_version`, Argus version, options, per-entry sha256 and row counts,
warnings), `data/<table>.ndjson` (one JSON object per line, sorted keys, BLOB as
`{"$b64": ...}`), `files/model-policy.json` (when the global models setting is
file-backed and not locked by `ARGUS_MODEL_POLICY`), `secrets.enc`, and
`bytes/<store key>`. The file name is
`argus-export-<UTC yyyymmddThhmmssZ>-v<version>.zip`.

## 3.3 Secrets

`secrets.mode` is `passphrase` (default; at least 12 characters) or `none`.
`secrets.enc` is a JSON envelope `{v, kdf, n, r, p, salt, nonce, ct}`: scrypt
derives an AES-256-GCM key from the passphrase; the header is the GCM
associated data. The payload holds the secret-store documents the accounts and
integrations reference, plus inline values lifted out of `env` maps (keys that
look like a token, secret, key, password or credential) in pool, account and
integration configs; the rows keep a `{"$secret": ref}` placeholder. With `none`,
accounts import disabled with the reason `secret not found: <ref>` and become
available after the secret is added and `POST /api/admin/secrets/reload` runs.
No response, event, log line or error body carries a secret or the passphrase;
the passphrase is never accepted in a URL.

## 3.4 Import order

1. Validate the zip, manifest, checksums and passphrase.
2. Preflight the target: schema version, emptiness, secret store writable, no
   secret name clash, every row's columns, every setting value.
3. `secrets.put` each entry (an existing name with a different value is `409
   secret_name_conflict`; an existing equal value is reused; nothing is
   overwritten).
4. Stage bytes in `<data_dir>/tmp`, checking size and sha256 against the rows.
5. One `db.write()` transaction: `PRAGMA defer_foreign_keys=ON`, upserts in
   batches of at most 1000 rows, normalisation (3.5), `knowledge_fts` rebuild,
   `PRAGMA foreign_key_check`, `instance.imported`; then bytes are promoted and
   the model policy is written (after `model_policy.validate`; skipped and
   reported when `ARGUS_MODEL_POLICY` locks it) before commit.
6. After commit, the same reload `POST /api/admin/secrets/reload` runs. A
   failure there is a warning in the report, not a rollback.

A failure in steps 3 to 5 rolls the transaction back, deletes the secrets this
import created and the files it promoted. Zip safety: absolute paths, `..`,
symlinks, encrypted or duplicate entries and names outside the layout are
`422 export_unsafe_entry`; the entry count and the declared uncompressed size
(`ARGUS_IMPORT_MAX_BYTES`, default 10 GiB) bound zip bombs. One export or import
runs at a time per process (`409 portability_busy`). The import is one long
write transaction on purpose: the target is empty and inert, so blocking its
writer is harmless, and all-or-nothing is the contract.

## 3.5 Normalisation (D3, D4, D6)

- `task_attempts.native_session`, `task_attempts.checkpoint_state` and
  `conversations.session_ref` are nulled.
- Claimed tasks become `ready`; `assignee_agent_id` and `lease_expires_at` are
  cleared, `attempt` and failure counters are kept, and the event
  `task.import_requeued {from_attempt}` is recorded. The claimed attempt row is
  left as exported: the attempt outcome vocabulary has no value for it.
- Pools import with `desired_replicas=0`, routines with `enabled=0`. The original
  values are in the report's `activate` list, not stored. `orchestrator.enabled`
  is kept as exported and listed there.
- A forge integration imported while the credential proxy is on sets
  `restart_required: true`.

## 3.6 Compatibility

An unknown `format_version` is `422 export_format_unsupported`. A
`schema_version` above the target's is `409 export_newer_than_target`; a lower or
equal one is allowed: rows are inserted by column name, an unknown column is `422
export_column_unknown`, and a NOT NULL column without a default that the export
lacks is `422 export_column_missing` naming table and column. A checksum
mismatch or unreadable entry is `422 export_corrupt`; a wrong passphrase is
`422 export_bad_passphrase`. A non-empty target is `409 target_not_empty`: empty
means no rows in tasks, accounts or integrations and no project besides
`global`.

## 3.7 Files

Artifact and attachment bytes are written only with `bytes:true`. An export
without them still carries the rows and warns how many files are absent; such an
artifact is listed but its content cannot be downloaded (the store has no file,
and `verify` reports it missing). A file missing at export time is skipped with
a warning.

## 3.8 Export while running

Export reads one `db.snapshot()`, so it is consistent and does not block
writers. Tasks that are claimed at that moment are exported as claimed and
requeued on import (3.5). The zip streams from a 0600 spool in
`<data_dir>/tmp`, deleted after the response.

## 3.9 Recipes

```
curl -sS -X POST "$ARGUS/api/admin/export" -H "Authorization: Bearer $ADMIN" \
  -H 'Content-Type: application/json' \
  -d '{"history":true,"bytes":false,"secrets":{"mode":"passphrase","passphrase":"..."}}' \
  -OJ
curl -sS -X POST "$ARGUS/api/admin/import?dry_run=true" -H "Authorization: Bearer $ADMIN" \
  -F file=@argus-export-....zip -F passphrase=...
curl -sS -X POST "$ARGUS/api/admin/import" -H "Authorization: Bearer $ADMIN" \
  -F file=@argus-export-....zip -F passphrase=...
```

`dry_run=true` runs every check, including the transaction, and rolls back; the
counts and warnings equal those of the real import. The report lists `counts`,
`warnings`, `requeued_tasks`, `activate`, `model_policy` and `restart_required`.

# 4. Open Questions

None.

# 5. Constraints

- Single node, no new service; `cryptography`, `zipfile` and `python-multipart`
  only.
- Secrets exist only inside `secrets.enc`; the report never has them.
- `argus backup`/`restore`, Litestream and the secrets file format are unchanged.

# 6. Implementation Consequences

- Code: `apps/api/src/argus_api/portability/` (`classification`, `crypto`,
  `manifest`, `export`, `import_`, `routes`); `admin.routes.reload_secret_store`
  is shared with the secrets reload route; `Settings.import_max_bytes`.
- Dashboard: `views/InstanceExport.tsx`, section "Instance" in Settings (global
  scope), helpers in `api.ts`: export options, a dry run and its report, then an
  explicit confirmation.
- Verified: round trip through the real services
  (`test_portability_roundtrip.py`), table classification, failure atomicity,
  zip safety, dry run and batch size at 50k tasks and 500k events
  (`test_portability_import_checks.py`), secret non-leakage, `none` mode and the
  admin-only REST surface (`test_portability_secrets.py`), the dashboard flow
  (`InstanceExport.test.tsx`).

## Verification boundary

- Commands: `uv run pytest apps/api/tests/test_portability_roundtrip.py
  apps/api/tests/test_portability_import_checks.py
  apps/api/tests/test_portability_secrets.py`; `pnpm test InstanceExport`.
- Verified: logical export/import through services and admin REST, refusal paths
  and zip safety, secret handling and dashboard dry-run flow.
- Not verified: moving instances across Argus versions with schema skew beyond
  the export-newer-than-target guard, or imports on hosts without a writable secret
  store other than the refusal path.
