"""What an export carries, as data (instance-export.spec.md 3.1).

Every table in the schema is listed once. A test fails for a table that is not
here, so a new migration cannot silently be left out of the export.
"""

# Tier `config`: always exported. Order is the insert order on import.
CONFIG_TABLES = (
    "projects",
    "project_runtimes",
    "settings",
    "accounts",
    "integrations",
    "pools",
    "task_kinds",
    "routines",
    "knowledge_pages",
    "knowledge_revisions",
    "knowledge_proposals",
    "task_drafts",
    "task_draft_publications",
)

# Tier `history`: exported unless the request sets `history: false`.
HISTORY_TABLES = (
    "conversations",
    "tasks",
    "task_deps",
    "task_knowledge",
    "task_integrations",
    "task_execution_routes",
    "task_steers",
    "task_command_blocks",
    "task_delivery_dispatches",
    "task_attempts",
    "model_executions",
    "model_selections",
    "attempt_accounts",
    "events",
    "account_usage",
    "usage_provisional",
    "decisions",
    "task_creation_keys",
    "messages",
    "conversation_usage",
    "message_attachments",
    "artifacts",
    "goals",
    "goal_revisions",
    "goal_criteria",
    "goal_task_links",
    "goal_task_criteria",
    "goal_evidence",
    "goal_verdicts",
    "goal_cycles",
    "goal_criteria_reviews",
    "goal_cycle_dispatches",
    "goal_usage",
    "merge_queue_entries",
    "merge_queue_halts",
)

# Tier `bytes`: bulky rows, exported only with `bytes: true`.
BYTES_TABLES = ("task_log", "task_changes")

# Never exported, in any mode.
NEVER_TABLES = (
    "agents",
    "tokens",
    "account_leases",
    "repository_leases",
    "task_lease_grants",
    "goal_pending_assessments",
    "instances",
    "host_supervisors",
    "runtime_hosts",
    "runtime_builds",
    "task_runtimes",
    "workspace_cleanup",
    "workspace_cleanup_runs",
    "account_quota",
    "account_quota_probe",
    "account_credit",
    "project_spec_index_cache",
    "knowledge_fts",
    "knowledge_fts_config",
    "knowledge_fts_content",
    "knowledge_fts_data",
    "knowledge_fts_docsize",
    "knowledge_fts_idx",
)

# Data-dir paths that never travel (documentation and a test; nothing reads them).
NEVER_FILES = (
    "argus.db",
    "secrets.sops.yaml",
    "engines-ledger.json",
    "proxy-ca",
    "admin-token",
    "argus.lock",
    "tools",
    "tmp",
    "backups",
    "artifacts/.staging",
    "merge-queue-logs",
)

EXPORTED_TABLES = (*CONFIG_TABLES, *HISTORY_TABLES, *BYTES_TABLES)
CLASSIFIED = frozenset((*EXPORTED_TABLES, *NEVER_TABLES))

# The orchestrator's system pool is re-created by the orchestrator setting.
SYSTEM_POOL = "orchestrator"


def tables_for(*, history: bool, include_bytes: bool) -> tuple[str, ...]:
    tables = list(CONFIG_TABLES)
    if history:
        tables += HISTORY_TABLES
        if include_bytes:
            tables += BYTES_TABLES
    return tuple(tables)
