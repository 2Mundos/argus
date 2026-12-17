"""The native worker pins the task's model policy and delegate context for the container."""

import json
from pathlib import Path

import pytest
from argus_core.accounts import AccountLease
from argus_core.tasks import ClaimedTask
from argus_worker.hooks import MODEL_POLICY_FILE, NativeAttemptHooks
from worker_support import lease_json, task_json

POLICY = {
    "implementation": {"claude": ["sonnet", "opus"], "codex": ["sol-6.1"]},
    "harness": {"codex": ["luna", "sol"], "claude": ["sonnet", "opus"]},
}
REVISION = "c2648128890106f262b4f5464210c2928a3fb66cd027a28de35d82732b62c1b8"
EXECUTION = {
    "version": 1,
    "source": "global",
    "revision": "ab" * 32,
    "difficulty": "standard",
    "alternative": {
        "id": "alt",
        "mode": "paired",
        "runtime": "worker",
        "harness": {
            "adapter": "claude",
            "provider": "anthropic",
            "model": {"source": "explicit", "id": "m-1"},
        },
        "executor": {
            "adapter": "codex",
            "provider": "openai",
            "model": {"source": "explicit", "id": "m-2"},
        },
    },
    "index": 0,
    "generation": 1,
    "harness": {
        "selector": {
            "adapter": "claude",
            "provider": "anthropic",
            "model": {"source": "explicit", "id": "m-1"},
        },
        "account_id": "eng",
        "model": "m-1",
        "lease_id": "lease-engine",
    },
    "executor": {
        "selector": {
            "adapter": "codex",
            "provider": "openai",
            "model": {"source": "explicit", "id": "m-2"},
        },
        "account_id": "exe",
        "model": "m-2",
        "lease_id": "lease-executor",
    },
}


def _leases() -> dict[str, AccountLease]:
    return {
        "engine": AccountLease.model_validate(
            lease_json("engine", "eng", provider="anthropic")
        ),
        "executor": AccountLease.model_validate(
            lease_json("executor", "exe", provider="openai")
        ),
    }


@pytest.mark.asyncio
async def test_legacy_policy_snapshot_is_canonical_and_carries_context(
    tmp_path: Path,
) -> None:
    task = ClaimedTask.model_validate(
        task_json(
            attempt=2,
            model_policy=POLICY,
            model_policy_revision=REVISION,
            executor_model={"executor": "codex", "model": "m-2"},
        )
    )
    hooks = NativeAttemptHooks(object(), group_dir=str(tmp_path), relay_interval_s=3600)
    await hooks.before_session_start(task, _leases())
    saved = json.loads((tmp_path / MODEL_POLICY_FILE).read_text())
    assert saved["revision"] == REVISION
    assert list(saved["policy"]) == ["harness", "implementation"]
    assert list(saved["policy"]["harness"]) == ["claude", "codex"]
    assert saved["context"] == {
        "task_id": "t1",
        "attempt": 2,
        "engine": "claude",
        "account_provider": "anthropic",
        "executor_account_provider": "openai",
        "engine_account_id": "eng",
        "executor_account_id": "exe",
        "preferred_executor": "codex",
        "executor_model": {"executor": "codex", "model": "m-2"},
        "model_switch": None,
        "complexity": "standard",
        "engine_settings": None,
        "executor_settings": None,
    }


@pytest.mark.asyncio
async def test_execution_snapshot_pins_the_exact_route_and_updates_on_lease_change(
    tmp_path: Path,
) -> None:
    task = ClaimedTask.model_validate(task_json(execution=EXECUTION))
    leases = _leases()
    hooks = NativeAttemptHooks(object(), group_dir=str(tmp_path), relay_interval_s=3600)
    await hooks.before_session_start(task, leases)
    saved = json.loads((tmp_path / MODEL_POLICY_FILE).read_text())
    assert saved["context"]["execution"] == {**EXECUTION, "candidates": []}
    assert saved["context"]["preferred_executor"] == "codex"
    assert saved["policy"] == {
        "harness": {"claude": ["m-1"]},
        "implementation": {"codex": ["m-2"]},
    }
    await hooks.on_started(task, "c1", leases)
    replacement = AccountLease.model_validate(
        lease_json("executor", "exe-2", provider="openai")
    )
    await hooks.on_lease_changed(task, {"executor": replacement})
    updated = json.loads((tmp_path / MODEL_POLICY_FILE).read_text())
    assert updated["context"]["executor_account_id"] == "exe-2"
    assert updated["context"]["executor_account_provider"] == "openai"
