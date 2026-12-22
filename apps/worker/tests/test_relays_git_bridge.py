"""Tests for the host-side GitBridgeRelay (`argus-task commit` and bridged `deliver`).

Covers positive commit/sync/publish flows, commit attribution parity with
`packages/worker-tools/engines/commit_attribution.py`, and negative security invariants:
read-only task refusal, protected git config/hooks, branch/path/workspace isolation,
attribution enforcement, and pre-push/deliver gates.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from argus_worker.delivery import GitIdentity
from argus_worker.relays.git_bridge import (
    GIT_BRIDGE_DIR_NAME,
    GIT_PROTOCOL,
    GIT_RECEIPTS_FILE,
    GIT_REQUESTS_FILE,
    GIT_RESPONSES_DIR,
    GIT_SPOOL_DIR,
    GIT_STATUS_FILE,
    PROHIBITED_TRAILER_RE,
    GitBridgeRelay,
    reset_git_bridge,
)
from argus_worker.workspace.checkout import (
    WORKER_GIT_HOOKS_PATH,
    prepare_task_workspace,
    task_branch,
    task_workspace_path,
)
from argus_worker.workspace.git import GitTimeout, git_with_env

TASK_ID = "11111111-2222-3333-4444-555555555555"
OTHER_TASK_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
REPO_URL = "https://github.com/acme/widget"
IDENTITY = GitIdentity("Argus Bot", "bot@example.invalid")


def _git_sync(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    base = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    base |= {
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Seed",
        "GIT_AUTHOR_EMAIL": "seed@example.invalid",
        "GIT_COMMITTER_NAME": "Seed",
        "GIT_COMMITTER_EMAIL": "seed@example.invalid",
    }
    if env:
        base |= env
    return subprocess.run(
        ["/usr/bin/git", *args],
        cwd=cwd,
        env=base,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


async def _make_repo_workspace(
    tmp_path: Path,
    task_id: str = TASK_ID,
    *,
    repository_url: str = REPO_URL,
) -> tuple[Path, Path, Path]:
    """Create a bare origin repo and a prepared task workspace with an initial commit."""
    seed = tmp_path / f"seed-{task_id[:8]}"
    seed.mkdir(parents=True, exist_ok=True)
    _git_sync(seed, "init", "-q", "-b", "main")
    (seed / "runbook.md").write_text("# Runbook\nv1\n")
    _git_sync(seed, "add", "runbook.md")
    _git_sync(seed, "commit", "-q", "-m", "initial commit")
    bare = tmp_path / f"bare-{task_id[:8]}.git"
    _git_sync(tmp_path, "clone", "-q", "--bare", str(seed), str(bare))

    group_dir = tmp_path / "group"
    group_dir.mkdir(parents=True, exist_ok=True)
    res = await prepare_task_workspace(
        group_dir=str(group_dir),
        task_id=task_id,
        repository_url=repository_url,
    )
    assert res.ok
    ws = Path(res.path)
    # Populate the task branch from the local bare repo while keeping origin URL = REPO_URL.
    _git_sync(ws, "fetch", "-q", str(bare), "+refs/heads/*:refs/remotes/origin/*")
    _git_sync(
        ws,
        "checkout",
        "-q",
        "--no-track",
        "-b",
        task_branch(task_id),
        "refs/remotes/origin/main",
    )
    return group_dir, ws, bare


def _enqueue(
    bridge_dir: Path,
    *,
    task_id: str = TASK_ID,
    attempt: int = 1,
    op: str = "commit",
    payload: bytes,
    extra: dict[str, Any] | None = None,
    nonce: str | None = None,
    request_id: str | None = None,
) -> tuple[str, str]:
    sha = hashlib.sha256(payload).hexdigest()
    req_id = (
        request_id or hashlib.sha256(f"{op}:{sha}:{extra}".encode()).hexdigest()[:32]
    )
    n = (
        nonce
        or hashlib.sha256(f"nonce:{req_id}:{len(payload)}".encode()).hexdigest()[:32]
    )
    (bridge_dir / GIT_SPOOL_DIR / n).write_bytes(payload)
    rec: dict[str, Any] = {
        "v": GIT_PROTOCOL,
        "type": "git",
        "request_id": req_id,
        "nonce": n,
        "task_id": task_id,
        "attempt": attempt,
        "op": op,
        "bytes": len(payload),
        "sha256": sha,
    }
    if extra:
        rec.update(extra)
    with (bridge_dir / GIT_REQUESTS_FILE).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    return req_id, n


def _receipts(bridge_dir: Path) -> list[dict[str, Any]]:
    path = bridge_dir / GIT_RECEIPTS_FILE
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_prohibited_trailer_regex_matches_commit_attribution_module() -> None:
    """Parity guard: host GitBridgeRelay and in-image commit_attribution.py reject the
    exact same prohibited attribution trailers."""
    import importlib.util

    root = Path(__file__).resolve().parents[3]
    mod_path = root / "packages" / "worker-tools" / "engines" / "commit_attribution.py"
    spec = importlib.util.spec_from_file_location("commit_attribution_parity", mod_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    samples = [
        "feat: clean commit\n\nBody text.",
        "feat: x\n\nCo-Authored-By: Bot <bot@example.com>",
        "feat: x\n\nco-authored-by: Bot <bot@example.com>",
        "feat: x\n\nContributed-By: Alice <a@example.com>",
        "feat: x\n\nHelped-by: Bob <b@example.com>",
        "feat: x\n\nReported-and-fixed-by: Carol <c@example.com>",
        "feat: x\n\nSuggested-by: Dave <d@example.com>",
        "feat: x\n\nThanks-to: Eve <e@example.com>",
        "feat: x\n\nAcked-and-tested-by: Frank <f@example.com>",
        "feat: mention Co-Authored-By in prose without leading trailer",
    ]
    for sample in samples:
        bridge_hit = PROHIBITED_TRAILER_RE.search(sample) is not None
        attr_hit = mod.prohibited_trailer_in_message(sample)
        assert bridge_hit == attr_hit, f"mismatch on {sample!r}"


async def test_commit_tracked_edit_verifies_contents_and_attribution(
    tmp_path: Path,
) -> None:
    group_dir, ws, _bare = await _make_repo_workspace(tmp_path)
    bridge_dir = reset_git_bridge(group_dir, writable=True)
    assert bridge_dir is not None

    (ws / "runbook.md").write_text("# Runbook\nv2 updated\n")
    (ws / "untracked-ignored.tmp").write_text("leave unstaged\n")

    relay = GitBridgeRelay(
        group_dir,
        TASK_ID,
        1,
        lambda: True,
        writable=True,
        repository_url=REPO_URL,
        git_identity=IDENTITY,
    )
    relay.open()
    req_id, _ = _enqueue(
        bridge_dir,
        op="commit",
        payload=b"docs: update runbook\n\nVerified tracked edit.\n",
        extra={"all": False, "paths": ["runbook.md"]},
    )
    await relay.poll()
    recs = _receipts(bridge_dir)
    assert len(recs) == 1
    r = recs[0]
    assert r["ok"] is True
    assert r["request_id"] == req_id
    assert r["op"] == "commit"
    assert r["branch"] == task_branch(TASK_ID)
    assert r["files"] == ["runbook.md"]
    assert r["author_name"] == IDENTITY.name
    assert r["author_email"] == IDENTITY.email
    assert r["committer_name"] == IDENTITY.name
    assert r["committer_email"] == IDENTITY.email

    # Verify real git state on disk.
    head = _git_sync(ws, "rev-parse", "HEAD")
    assert r["sha"] == head
    assert _git_sync(ws, "show", "HEAD:runbook.md") == "# Runbook\nv2 updated"
    assert (
        _git_sync(ws, "log", "-1", "--format=%an <%ae>|%cn <%ce>|%s", "HEAD")
        == "Argus Bot <bot@example.invalid>|Argus Bot <bot@example.invalid>|docs: update runbook"
    )
    # Untracked file was not staged when explicit paths were given.
    assert "?? untracked-ignored.tmp" in _git_sync(ws, "status", "--porcelain")
    # core.hooksPath remained intact.
    assert (
        _git_sync(
            ws,
            "config",
            "--file",
            str(ws / ".git" / "config"),
            "--get",
            "core.hooksPath",
        )
        == WORKER_GIT_HOOKS_PATH
    )
    await relay.stop()
    assert not (bridge_dir / GIT_STATUS_FILE).exists()


async def test_read_only_task_cannot_commit_and_has_no_bridge(tmp_path: Path) -> None:
    group_dir, ws, _bare = await _make_repo_workspace(tmp_path)
    head_before = _git_sync(ws, "rev-parse", "HEAD")
    (ws / "runbook.md").write_text("# Runbook\nattempted write\n")

    # Non-writable reset creates no directory and removes any pre-existing one.
    assert reset_git_bridge(group_dir, writable=True) is not None
    assert (group_dir / GIT_BRIDGE_DIR_NAME).is_dir()
    assert reset_git_bridge(group_dir, writable=False) is None
    assert not (group_dir / GIT_BRIDGE_DIR_NAME).exists()

    # Defense in depth: even if a bridge directory + request are forged for a read-only relay,
    # GitBridgeRelay refuses with `read_only_task` and creates no commit.
    forged_dir = reset_git_bridge(group_dir, writable=True)
    assert forged_dir is not None
    relay = GitBridgeRelay(
        group_dir,
        TASK_ID,
        1,
        lambda: True,
        writable=False,
        repository_url=REPO_URL,
        git_identity=IDENTITY,
    )
    _enqueue(forged_dir, op="commit", payload=b"feat: forbidden", extra={"all": True})
    await relay.poll()
    recs = _receipts(forged_dir)
    assert len(recs) == 1
    assert recs[0]["ok"] is False
    assert recs[0]["error"]["code"] == "read_only_task"
    assert _git_sync(ws, "rev-parse", "HEAD") == head_before


@pytest.mark.parametrize(
    ("payload", "extra", "want_code"),
    [
        (
            b"feat: bad\n\nCo-Authored-By: Evil <e@example.com>\n",
            {"all": True},
            "commit_coauthor_trailer",
        ),
        (
            b"feat: bad\n\nSuggested-by: Someone <s@example.com>\n",
            {"all": True},
            "commit_coauthor_trailer",
        ),
        (b"   \n\t  ", {"all": True}, "invalid_request"),
        (
            b"feat: override author",
            {"all": True, "author": "Spoof <s@x.test>"},
            "policy_denied",
        ),
        (b"feat: skip hooks", {"all": True, "no_verify": True}, "policy_denied"),
        (
            b"feat: override hooks",
            {"all": True, "hooks_path": "/tmp/evil"},
            "policy_denied",
        ),
        (
            b"feat: path traversal",
            {"all": False, "paths": ["../escape.txt"]},
            "invalid_path",
        ),
        (b"feat: abs path", {"all": False, "paths": ["/etc/passwd"]}, "invalid_path"),
        (b"feat: flag inject", {"all": False, "paths": ["-A"]}, "invalid_path"),
        (b"feat: dot git", {"all": False, "paths": [".git/config"]}, "protected_path"),
        (
            b"feat: dot git hooks",
            {"all": False, "paths": [".git/hooks/commit-msg"]},
            "protected_path",
        ),
    ],
)
async def test_commit_rejects_attribution_override_and_path_attacks(
    tmp_path: Path,
    payload: bytes,
    extra: dict[str, Any],
    want_code: str,
) -> None:
    group_dir, ws, _bare = await _make_repo_workspace(tmp_path)
    bridge_dir = reset_git_bridge(group_dir, writable=True)
    assert bridge_dir is not None
    head_before = _git_sync(ws, "rev-parse", "HEAD")
    (ws / "runbook.md").write_text("# Runbook\nmodified\n")

    relay = GitBridgeRelay(
        group_dir,
        TASK_ID,
        1,
        lambda: True,
        writable=True,
        repository_url=REPO_URL,
        git_identity=IDENTITY,
    )
    _enqueue(bridge_dir, op="commit", payload=payload, extra=extra)
    await relay.poll()
    recs = _receipts(bridge_dir)
    assert len(recs) == 1
    assert recs[0]["ok"] is False
    assert recs[0]["error"]["code"] == want_code
    assert _git_sync(ws, "rev-parse", "HEAD") == head_before


async def test_commit_rejects_missing_identity_and_protected_git_config_tampering(
    tmp_path: Path,
) -> None:
    group_dir, ws, _bare = await _make_repo_workspace(tmp_path)
    bridge_dir = reset_git_bridge(group_dir, writable=True)
    assert bridge_dir is not None
    head_before = _git_sync(ws, "rev-parse", "HEAD")
    (ws / "runbook.md").write_text("# Runbook\nmodified\n")

    # 1. Missing git identity fails closed.
    no_id_relay = GitBridgeRelay(
        group_dir,
        TASK_ID,
        1,
        lambda: True,
        writable=True,
        repository_url=REPO_URL,
        git_identity=None,
    )
    _enqueue(bridge_dir, op="commit", payload=b"feat: no id", extra={"all": True})
    await no_id_relay.poll()
    assert _receipts(bridge_dir)[-1]["error"]["code"] == "git_identity_missing"
    assert _git_sync(ws, "rev-parse", "HEAD") == head_before

    # 2. Tampered core.hooksPath is rejected.
    _git_sync(ws, "config", "core.hooksPath", "/tmp/evil-hooks")
    relay = GitBridgeRelay(
        group_dir,
        TASK_ID,
        1,
        lambda: True,
        writable=True,
        repository_url=REPO_URL,
        git_identity=IDENTITY,
    )
    _enqueue(bridge_dir, op="commit", payload=b"feat: bad hooks", extra={"all": True})
    await relay.poll()
    assert _receipts(bridge_dir)[-1]["error"]["code"] == "protected_git_config"
    assert _git_sync(ws, "rev-parse", "HEAD") == head_before

    # Restore core.hooksPath, then inject a non-inert core.fsmonitor key.
    _git_sync(ws, "config", "core.hooksPath", WORKER_GIT_HOOKS_PATH)
    _git_sync(ws, "config", "core.fsmonitor", "/tmp/pwn.sh")
    _enqueue(bridge_dir, op="commit", payload=b"feat: fsmonitor", extra={"all": True})
    await relay.poll()
    assert _receipts(bridge_dir)[-1]["error"]["code"] == "protected_git_config"
    assert _git_sync(ws, "rev-parse", "HEAD") == head_before

    # Remove fsmonitor, then plant .git/objects/info/alternates.
    _git_sync(ws, "config", "--unset", "core.fsmonitor")
    alt = ws / ".git" / "objects" / "info" / "alternates"
    alt.parent.mkdir(parents=True, exist_ok=True)
    alt.write_text("/tmp/other\n")
    _enqueue(bridge_dir, op="commit", payload=b"feat: alternates", extra={"all": True})
    await relay.poll()
    assert _receipts(bridge_dir)[-1]["error"]["code"] == "protected_git_config"
    assert _git_sync(ws, "rev-parse", "HEAD") == head_before
    alt.unlink()

    # 3. Wrong branch (main instead of task branch) is rejected.
    _git_sync(ws, "checkout", "-q", "-b", "main")
    _enqueue(bridge_dir, op="commit", payload=b"feat: on main", extra={"all": True})
    await relay.poll()
    assert _receipts(bridge_dir)[-1]["error"]["code"] == "branch_mismatch"
    assert _git_sync(ws, "rev-parse", "HEAD") == head_before


async def test_unrelated_workspace_and_symlink_escape_remain_protected(
    tmp_path: Path,
) -> None:
    group_dir, ws, _bare = await _make_repo_workspace(tmp_path, task_id=TASK_ID)
    # Create a sibling unrelated workspace in the same group_dir.
    res_other = await prepare_task_workspace(
        group_dir=str(group_dir),
        task_id=OTHER_TASK_ID,
        repository_url="https://github.com/other/secret",
    )
    assert res_other.ok
    other_ws = Path(res_other.path)
    (other_ws / "secret.txt").write_text("do not touch\n")

    # Plant a symlink directory inside ws pointing at the sibling workspace.
    (ws / "escape").symlink_to(other_ws)
    bridge_dir = reset_git_bridge(group_dir, writable=True)
    assert bridge_dir is not None
    head_before = _git_sync(ws, "rev-parse", "HEAD")

    relay = GitBridgeRelay(
        group_dir,
        TASK_ID,
        1,
        lambda: True,
        writable=True,
        repository_url=REPO_URL,
        git_identity=IDENTITY,
    )
    # Attempt to stage through symlink into unrelated workspace.
    _enqueue(
        bridge_dir,
        op="commit",
        payload=b"feat: symlink escape",
        extra={"all": False, "paths": ["escape/secret.txt"]},
    )
    # Attempt to spoof OTHER_TASK_ID in request.
    _enqueue(
        bridge_dir,
        task_id=OTHER_TASK_ID,
        op="commit",
        payload=b"feat: wrong task",
        extra={"all": True},
    )
    await relay.poll()
    recs = _receipts(bridge_dir)
    assert [r["error"]["code"] for r in recs] == ["outside_workspace", "wrong_task"]
    assert _git_sync(ws, "rev-parse", "HEAD") == head_before
    # Unrelated workspace stayed completely untouched.
    assert (other_ws / "secret.txt").read_text() == "do not touch\n"
    assert Path(task_workspace_path(str(group_dir), OTHER_TASK_ID)) == other_ws


async def test_sync_and_publish_enforces_refs_only_attribution_and_expected_head(
    tmp_path: Path,
) -> None:
    group_dir, ws, bare = await _make_repo_workspace(tmp_path)
    bridge_dir = reset_git_bridge(group_dir, writable=True)
    assert bridge_dir is not None

    # Point workspace origin to local bare repo URL ONLY in our fake remote_git wrapper
    # while keeping .git/config origin at REPO_URL (production invariant).
    from argus_worker.workspace.git import default_git

    async def local_remote_git(args: list[str], cwd: str, ceiling: str) -> str:
        rewritten = [str(bare) if a == "origin" else a for a in args]
        return await default_git(rewritten, cwd, ceiling)

    created_prs: list[dict[str, Any]] = []

    def forge_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/repos/acme/widget":
            return httpx.Response(200, json={"default_branch": "main"})
        if request.method == "GET" and request.url.path == "/repos/acme/widget/pulls":
            return httpx.Response(200, json=[])
        if request.method == "POST" and request.url.path == "/repos/acme/widget/pulls":
            body = json.loads(request.content)
            created_prs.append(body)
            return httpx.Response(
                201,
                json={
                    "number": 9,
                    "html_url": "https://github.com/acme/widget/pull/9",
                    "head": {
                        "sha": _git_sync(
                            bare, "rev-parse", f"refs/heads/{body['head']}"
                        )
                    },
                    "base": {"ref": body["base"]},
                },
            )
        return httpx.Response(404)

    relay = GitBridgeRelay(
        group_dir,
        TASK_ID,
        1,
        lambda: True,
        writable=True,
        repository_url=REPO_URL,
        git_identity=IDENTITY,
        remote_git=local_remote_git,
        pr_body_refs_only=True,
        forge_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(forge_handler)
        ),
    )

    # 1. Edit & commit via bridge.
    (ws / "runbook.md").write_text("# Runbook\nv3\n")
    _enqueue(
        bridge_dir,
        op="commit",
        payload=b"docs: update runbook to v3",
        extra={"all": False, "paths": ["runbook.md"]},
    )
    await relay.poll()
    commit_rec = _receipts(bridge_dir)[-1]
    assert commit_rec["ok"] is True
    sha = commit_rec["sha"]

    # 2. Sync succeeds.
    _enqueue(bridge_dir, op="sync", payload=json.dumps({"base": None}).encode())
    await relay.poll()
    sync_rec = _receipts(bridge_dir)[-1]
    assert sync_rec["ok"] is True
    assert sync_rec["base"] == "main"
    assert sync_rec["head_sha"] == sha
    assert sync_rec["rebased"] is False

    # 3. Publish with closing keyword rejected when pr_body_refs_only=True.
    _enqueue(
        bridge_dir,
        op="publish",
        payload=json.dumps(
            {
                "expected_head": sha,
                "base": "main",
                "title": "Update runbook",
                "body": "Closes #42",
            }
        ).encode(),
    )
    await relay.poll()
    assert _receipts(bridge_dir)[-1]["error"]["code"] == "pr_body_closing_keyword"
    assert not created_prs

    # 4. Publish with wrong expected_head rejected.
    _enqueue(
        bridge_dir,
        op="publish",
        payload=json.dumps(
            {
                "expected_head": "0" * 40,
                "base": "main",
                "title": "Update runbook",
                "body": "Refs #42",
            }
        ).encode(),
    )
    await relay.poll()
    assert _receipts(bridge_dir)[-1]["error"]["code"] == "head_mismatch"
    assert not created_prs

    # 5. Valid publish pushes branch and creates PR #9.
    _enqueue(
        bridge_dir,
        op="publish",
        payload=json.dumps(
            {
                "expected_head": sha,
                "base": "main",
                "title": "Update runbook",
                "body": "Refs #42",
            }
        ).encode(),
    )
    await relay.poll()
    pub_rec = _receipts(bridge_dir)[-1]
    assert pub_rec["ok"] is True
    assert pub_rec["url"] == "https://github.com/acme/widget/pull/9"
    assert pub_rec["number"] == 9
    assert pub_rec["head_sha"] == sha
    assert pub_rec["created"] is True
    assert _git_sync(bare, "rev-parse", f"refs/heads/{task_branch(TASK_ID)}") == sha
    assert created_prs == [
        {
            "title": "Update runbook",
            "head": task_branch(TASK_ID),
            "base": "main",
            "body": "Refs #42",
        }
    ]


async def test_publish_refuses_outgoing_coauthor_trailer_and_sync_aborts_rebase_conflict(
    tmp_path: Path,
) -> None:
    group_dir, ws, bare = await _make_repo_workspace(tmp_path)
    bridge_dir = reset_git_bridge(group_dir, writable=True)
    assert bridge_dir is not None

    from argus_worker.workspace.git import default_git

    async def local_remote_git(args: list[str], cwd: str, ceiling: str) -> str:
        rewritten = [str(bare) if a == "origin" else a for a in args]
        return await default_git(rewritten, cwd, ceiling)

    pushed: list[list[str]] = []

    async def recording_remote_git(args: list[str], cwd: str, ceiling: str) -> str:
        if args and args[0] == "push":
            pushed.append(list(args))
        return await local_remote_git(args, cwd, ceiling)

    relay = GitBridgeRelay(
        group_dir,
        TASK_ID,
        1,
        lambda: True,
        writable=True,
        repository_url=REPO_URL,
        git_identity=IDENTITY,
        remote_git=recording_remote_git,
    )

    # Plant an outgoing commit with a Co-Authored-By trailer directly (simulating a
    # pre-existing commit on the branch) and prove publish refuses it before pushing.
    (ws / "runbook.md").write_text("# Runbook\nconflict-local\n")
    _git_sync(ws, "add", "runbook.md")
    _git_sync(
        ws,
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "-q",
        "-m",
        "docs: local\n\nCo-Authored-By: Bad <b@example.com>",
    )
    bad_sha = _git_sync(ws, "rev-parse", "HEAD")
    _enqueue(
        bridge_dir,
        op="publish",
        payload=json.dumps(
            {"expected_head": bad_sha, "base": "main", "title": "t", "body": "b"}
        ).encode(),
    )
    await relay.poll()
    assert _receipts(bridge_dir)[-1]["error"]["code"] == "push_outgoing_trailer"
    assert not pushed

    # Advance bare repo's main with a conflicting edit to runbook.md, then run sync.
    other = tmp_path / "advance-main"
    _git_sync(tmp_path, "clone", "-q", str(bare), str(other))
    (other / "runbook.md").write_text("# Runbook\nconflict-upstream\n")
    _git_sync(other, "add", "runbook.md")
    _git_sync(other, "commit", "-q", "-m", "upstream conflict")
    _git_sync(other, "push", "-q", "origin", "HEAD:main")

    _enqueue(bridge_dir, op="sync", payload=json.dumps({"base": "main"}).encode())
    await relay.poll()
    conflict_rec = _receipts(bridge_dir)[-1]
    assert conflict_rec["ok"] is False
    assert conflict_rec["error"]["code"] == "rebase_conflict"
    assert "runbook.md" in conflict_rec["error"]["message"]
    # Rebase was aborted cleanly (no rebase-merge dir left behind).
    assert not (ws / ".git" / "rebase-merge").exists()
    assert _git_sync(ws, "rev-parse", "HEAD") == bad_sha


async def test_symlink_spool_and_inactive_attempt_are_refused(tmp_path: Path) -> None:
    group_dir, ws, _bare = await _make_repo_workspace(tmp_path)
    bridge_dir = reset_git_bridge(group_dir, writable=True)
    assert bridge_dir is not None
    head_before = _git_sync(ws, "rev-parse", "HEAD")
    (ws / "runbook.md").write_text("# Runbook\nsymlink-test\n")

    # 1. Symlinked spool file is rejected by SpoolRelay (`unsafe_spool`).
    outside = tmp_path / "secret.txt"
    outside.write_text("docs: from symlink")
    data = outside.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    nonce = "a" * 32
    req_id = "b" * 32
    (bridge_dir / GIT_SPOOL_DIR / nonce).symlink_to(outside)
    with (bridge_dir / GIT_REQUESTS_FILE).open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "v": GIT_PROTOCOL,
                    "type": "git",
                    "request_id": req_id,
                    "nonce": nonce,
                    "task_id": TASK_ID,
                    "attempt": 1,
                    "op": "commit",
                    "all": True,
                    "bytes": len(data),
                    "sha256": sha,
                }
            )
            + "\n"
        )
    active = True
    relay = GitBridgeRelay(
        group_dir,
        TASK_ID,
        1,
        lambda: active,
        writable=True,
        repository_url=REPO_URL,
        git_identity=IDENTITY,
    )
    await relay.poll()
    assert _receipts(bridge_dir)[-1]["error"]["code"] == "unsafe_spool"
    assert _git_sync(ws, "rev-parse", "HEAD") == head_before

    # 2. Inactive attempt is rejected (`no_active_attempt`).
    active = False
    _enqueue(bridge_dir, op="commit", payload=b"docs: late", extra={"all": True})
    await relay.poll()
    assert _receipts(bridge_dir)[-1]["error"]["code"] == "no_active_attempt"
    assert _git_sync(ws, "rev-parse", "HEAD") == head_before


async def test_forge_read_serves_allowlisted_reads_log_redirect_and_pr_published_hook(
    tmp_path: Path,
) -> None:
    group_dir, _ws, _bare = await _make_repo_workspace(tmp_path)
    bridge_dir = reset_git_bridge(group_dir, writable=True)
    assert bridge_dir is not None

    seen_requests: list[tuple[str, str, dict[str, str]]] = []
    head_sha = "a" * 40

    def forge_handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((request.method, str(request.url), dict(request.headers)))
        if request.url.host == "api.github.com":
            if request.url.path == "/repos/acme/widget/pulls/7":
                return httpx.Response(
                    200,
                    json={"number": 7, "state": "open", "head": {"sha": head_sha}},
                    headers={
                        "Content-Type": "application/json",
                        "Set-Cookie": "secret=nope",
                        "X-RateLimit-Remaining": "4999",
                    },
                )
            if request.url.path == f"/repos/acme/widget/commits/{head_sha}/check-runs":
                return httpx.Response(
                    200,
                    json={
                        "total_count": 1,
                        "check_runs": [
                            {
                                "id": 10,
                                "name": "ci",
                                "status": "completed",
                                "conclusion": "success",
                            }
                        ],
                    },
                    headers={
                        "Content-Type": "application/json",
                        "Link": '<https://api.github.com/next>; rel="last"',
                    },
                )
            if request.url.path == "/repos/acme/widget/actions/jobs/55/logs":
                return httpx.Response(
                    302,
                    headers={
                        "Location": "https://pipelines.actions.githubusercontent.com/logs/55?sig=ok"
                    },
                )
        if request.url.host == "pipelines.actions.githubusercontent.com":
            # Signed storage hop must not receive GitHub API headers.
            assert "x-github-api-version" not in {k.lower() for k in request.headers}
            return httpx.Response(200, text="line 1\nAssertionError: boom\n")
        return httpx.Response(404)

    relay = GitBridgeRelay(
        group_dir,
        TASK_ID,
        1,
        lambda: True,
        writable=True,
        repository_url=REPO_URL,
        git_identity=IDENTITY,
        forge_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(forge_handler)
        ),
    )
    relay.open()
    status = json.loads((bridge_dir / GIT_STATUS_FILE).read_text())
    assert "forge_read" in status["operations"]

    _enqueue(
        bridge_dir,
        op="forge_read",
        payload=json.dumps(
            {"path": "/pulls/7", "repository": REPO_URL, "timeout_ms": 5000}
        ).encode(),
        request_id="1" * 32,
        nonce="1" * 32,
    )
    _enqueue(
        bridge_dir,
        op="forge_read",
        payload=json.dumps(
            {
                "path": f"/commits/{head_sha}/check-runs",
                "query": {"page": "1", "per_page": "50"},
                "repository": REPO_URL,
            }
        ).encode(),
        request_id="2" * 32,
        nonce="2" * 32,
    )
    _enqueue(
        bridge_dir,
        op="forge_read",
        payload=json.dumps({"path": "/actions/jobs/55/logs"}).encode(),
        request_id="3" * 32,
        nonce="3" * 32,
    )
    await relay.poll()
    recs = _receipts(bridge_dir)
    assert len(recs) == 3

    pr_rec, cr_rec, log_rec = recs
    assert pr_rec["ok"] is True
    assert pr_rec["op"] == "forge_read"
    assert pr_rec["status"] == 200
    assert "set-cookie" not in pr_rec["headers"]
    assert pr_rec["headers"]["x-ratelimit-remaining"] == "4999"
    pr_body = (bridge_dir / GIT_RESPONSES_DIR / pr_rec["response_file"]).read_bytes()
    assert len(pr_body) == pr_rec["response_bytes"]
    assert hashlib.sha256(pr_body).hexdigest() == pr_rec["response_sha256"]
    assert json.loads(pr_body)["head"]["sha"] == head_sha

    assert cr_rec["ok"] is True
    cr_body = (bridge_dir / GIT_RESPONSES_DIR / cr_rec["response_file"]).read_bytes()
    assert json.loads(cr_body)["check_runs"][0]["conclusion"] == "success"

    assert log_rec["ok"] is True
    log_body = (bridge_dir / GIT_RESPONSES_DIR / log_rec["response_file"]).read_text()
    assert "AssertionError: boom" in log_body
    assert all(m == "GET" for m, _, _ in seen_requests)

    # Read allowance is separate from the 50-request write allowance.
    for i in range(55):
        rid = f"{i + 100:032x}"
        _enqueue(
            bridge_dir,
            op="forge_read",
            payload=json.dumps({"path": "/pulls/7"}).encode(),
            request_id=rid,
            nonce=rid,
        )
    await relay.poll()
    assert len(_receipts(bridge_dir)) == 58
    assert all(r["ok"] is True for r in _receipts(bridge_dir))


@pytest.mark.parametrize(
    ("payload", "want_code"),
    [
        (
            {"path": "/pulls/7", "repository": "https://github.com/other/repo"},
            "policy_denied",
        ),
        ({"path": "/pulls/7", "method": "POST"}, "policy_denied"),
        (
            {
                "path": "/pulls/7",
                "url": "https://api.github.com/repos/other/repo/pulls/1",
            },
            "policy_denied",
        ),
        (
            {"path": "/pulls/7", "headers": {"Authorization": "Bearer x"}},
            "policy_denied",
        ),
        ({"path": "/pulls/7/merge"}, "policy_denied"),
        ({"path": "/contents/README.md"}, "policy_denied"),
        ({"path": "/actions/secrets"}, "policy_denied"),
        ({"path": "/pulls/../secrets"}, "policy_denied"),
        ({"path": "/pulls/%37"}, "policy_denied"),
        ({"path": "/pulls/7", "query": {"state": "open"}}, "policy_denied"),
        ({"path": "/actions/runs", "query": {"evil": "1"}}, "policy_denied"),
        ({"path": "/pulls/7", "unknown_key": 1}, "invalid_request"),
        ({"path": "/pulls/7", "timeout_ms": "fast"}, "invalid_request"),
    ],
)
async def test_forge_read_enforces_least_privilege_allowlist(
    tmp_path: Path, payload: dict[str, Any], want_code: str
) -> None:
    group_dir, _ws, _bare = await _make_repo_workspace(tmp_path)
    bridge_dir = reset_git_bridge(group_dir, writable=True)
    assert bridge_dir is not None
    upstream_hits: list[str] = []

    def forge_handler(request: httpx.Request) -> httpx.Response:
        upstream_hits.append(str(request.url))
        return httpx.Response(200, json={})

    relay = GitBridgeRelay(
        group_dir,
        TASK_ID,
        1,
        lambda: True,
        writable=True,
        repository_url=REPO_URL,
        git_identity=IDENTITY,
        forge_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(forge_handler)
        ),
    )
    _enqueue(bridge_dir, op="forge_read", payload=json.dumps(payload).encode())
    await relay.poll()
    rec = _receipts(bridge_dir)[-1]
    assert rec["ok"] is False
    assert rec["error"]["code"] == want_code
    assert not upstream_hits


async def test_forge_read_rejects_read_only_redirects_oversize_and_maps_transport_errors(
    tmp_path: Path,
) -> None:
    group_dir, _ws, _bare = await _make_repo_workspace(tmp_path)
    bridge_dir = reset_git_bridge(group_dir, writable=True)
    assert bridge_dir is not None

    # 1. Read-only relay refuses forge_read with read_only_task.
    ro_relay = GitBridgeRelay(
        group_dir,
        TASK_ID,
        1,
        lambda: True,
        writable=False,
        repository_url=REPO_URL,
        git_identity=IDENTITY,
    )
    _enqueue(
        bridge_dir,
        op="forge_read",
        payload=json.dumps({"path": "/pulls/7"}).encode(),
        request_id="a" * 32,
        nonce="a" * 32,
    )
    await ro_relay.poll()
    assert _receipts(bridge_dir)[-1]["error"]["code"] == "read_only_task"

    # 2. Disallowed redirects, 401/403 body stripping, oversize, timeout, transport error.
    mode = {"kind": "json_redirect"}

    def forge_handler(request: httpx.Request) -> httpx.Response:
        k = mode["kind"]
        if k == "json_redirect":
            return httpx.Response(302, headers={"Location": "https://evil.example/x"})
        if k == "bad_log_redirect":
            return httpx.Response(
                302, headers={"Location": "https://evil.example/log?sig=1"}
            )
        if k == "auth_error":
            return httpx.Response(403, text="secret gateway error body with token")
        if k == "oversize":
            return httpx.Response(
                200, headers={"Content-Length": str(10 * 1024 * 1024)}, text="x"
            )
        if k == "timeout":
            raise httpx.ReadTimeout("timed out")
        if k == "transport":
            raise httpx.ConnectError(
                "connection refused to http://user:secretpw@proxy:10256"
            )
        return httpx.Response(200, json={})

    bridge_dir = reset_git_bridge(group_dir, writable=True)
    assert bridge_dir is not None
    relay = GitBridgeRelay(
        group_dir,
        TASK_ID,
        1,
        lambda: True,
        writable=True,
        repository_url=REPO_URL,
        git_identity=IDENTITY,
        forge_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(forge_handler)
        ),
    )

    for idx, (k, path) in enumerate(
        [
            ("json_redirect", "/pulls/7"),
            ("bad_log_redirect", "/actions/jobs/55/logs"),
            ("auth_error", "/pulls/7"),
            ("oversize", "/pulls/7"),
            ("timeout", "/pulls/7"),
            ("transport", "/pulls/7"),
        ],
        start=1,
    ):
        mode["kind"] = k
        rid = f"{idx:032x}"
        _enqueue(
            bridge_dir,
            op="forge_read",
            payload=json.dumps({"path": path}).encode(),
            request_id=rid,
            nonce=rid,
        )
        await relay.poll()

    recs = _receipts(bridge_dir)
    assert recs[0]["ok"] is False and recs[0]["error"]["code"] == "policy_denied"
    assert recs[1]["ok"] is False and recs[1]["error"]["code"] == "policy_denied"
    # 403 returns status 403 with empty body (gateway body stripped).
    assert recs[2]["ok"] is True
    assert recs[2]["status"] == 403
    assert recs[2]["response_bytes"] == 0
    assert recs[2]["response_file"] is None
    assert recs[3]["ok"] is False and recs[3]["error"]["code"] == "limit_exceeded"
    assert recs[4]["ok"] is False and recs[4]["error"]["code"] == "forge_timeout"
    assert recs[4]["error"]["retryable"] is True
    assert recs[5]["ok"] is False and recs[5]["error"]["code"] == "forge_transport"
    assert recs[5]["error"]["retryable"] is True
    # Raw proxy URL / password from exception must never leak into the receipt.
    assert "secretpw" not in json.dumps(recs[5])


async def test_publish_invokes_on_pr_published_callback(tmp_path: Path) -> None:
    group_dir, ws, bare = await _make_repo_workspace(tmp_path)
    bridge_dir = reset_git_bridge(group_dir, writable=True)
    assert bridge_dir is not None

    from argus_worker.workspace.git import default_git

    async def local_remote_git(args: list[str], cwd: str, ceiling: str) -> str:
        rewritten = [str(bare) if a == "origin" else a for a in args]
        return await default_git(rewritten, cwd, ceiling)

    def forge_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/repos/acme/widget":
            return httpx.Response(200, json={"default_branch": "main"})
        if request.method == "GET" and request.url.path == "/repos/acme/widget/pulls":
            return httpx.Response(200, json=[])
        if request.method == "POST" and request.url.path == "/repos/acme/widget/pulls":
            return httpx.Response(
                201,
                json={
                    "number": 42,
                    "html_url": "https://github.com/acme/widget/pull/42",
                },
            )
        return httpx.Response(404)

    published: list[tuple[int, str, str]] = []

    async def on_published(number: int, url: str, head_sha: str) -> None:
        published.append((number, url, head_sha))

    relay = GitBridgeRelay(
        group_dir,
        TASK_ID,
        1,
        lambda: True,
        writable=True,
        repository_url=REPO_URL,
        git_identity=IDENTITY,
        remote_git=local_remote_git,
        forge_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(forge_handler)
        ),
        on_pr_published=on_published,
    )
    (ws / "runbook.md").write_text("# Runbook\nbound\n")
    _enqueue(
        bridge_dir,
        op="commit",
        payload=b"docs: bind pr",
        extra={"all": False, "paths": ["runbook.md"]},
    )
    await relay.poll()
    sha = _receipts(bridge_dir)[-1]["sha"]
    _enqueue(
        bridge_dir,
        op="publish",
        payload=json.dumps(
            {"expected_head": sha, "base": "main", "title": "Bound PR", "body": ""}
        ).encode(),
    )
    await relay.poll()
    assert published == [(42, "https://github.com/acme/widget/pull/42", sha)]


async def test_publish_is_bound_to_the_remote_head_the_checks_saw(
    tmp_path: Path,
) -> None:
    """Between `sync` and `publish` the repository's checks run for minutes: a branch that
    moved meanwhile is refused, a move that beats the push loses to the lease, a push that
    lands is a success whatever it reported, and a rebase whose checks failed stays
    publishable, also by the next attempt's relay, but only over what it replaced."""
    group_dir, ws, bare = await _make_repo_workspace(tmp_path)
    bridge_dir = reset_git_bridge(group_dir, writable=True)
    assert bridge_dir is not None
    ref = f"refs/heads/{task_branch(TASK_ID)}"
    # The real `origin`, so Git keeps its remote-tracking refs, with its URL rewritten.
    to_bare = git_with_env(
        {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{bare}.insteadOf",
            "GIT_CONFIG_VALUE_0": REPO_URL,
        }
    )
    before_push: list[Callable[[], object]] = []
    lose_reply = False

    async def remote_git(args: list[str], cwd: str, ceiling: str) -> str:
        if args[0] == "push" and before_push:
            before_push.pop()()
        out = await to_bare(args, cwd, ceiling)
        if args[0] == "push" and lose_reply:
            raise GitTimeout("git push timed out")
        return out

    opened: list[str] = []

    def forge(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[])
        opened.append(json.loads(request.content)["head"])
        return httpx.Response(201, json={"number": 1, "html_url": "https://x/1"})

    def new_relay() -> GitBridgeRelay:
        return GitBridgeRelay(
            group_dir,
            TASK_ID,
            1,
            lambda: True,
            writable=True,
            repository_url=REPO_URL,
            git_identity=IDENTITY,
            remote_git=remote_git,
            forge_client_factory=lambda: httpx.AsyncClient(
                transport=httpx.MockTransport(forge)
            ),
        )

    relay = new_relay()
    calls = 0

    async def ask(op: str, payload: Any, **extra: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        _enqueue(
            bridge_dir, op=op, payload=data, extra=extra, request_id=f"{calls:032x}"
        )
        await relay.poll()
        return _receipts(bridge_dir)[-1]

    async def commit(text: str) -> str:
        (ws / "work.md").write_text(text)
        rec = await ask("commit", text.encode(), all=True, paths=[])
        return rec["sha"]

    async def sync() -> dict[str, Any]:
        return await ask("sync", {"base": "main"})

    async def publish(synced: dict[str, Any]) -> dict[str, Any]:
        return await ask(
            "publish",
            {
                "expected_head": synced["head_sha"],
                "expected_remote": synced["remote_sha"],
                "base": "main",
            },
        )

    def remote() -> str:
        return _git_sync(bare, "for-each-ref", "--format=%(objectname)", ref)

    def foreign(name: str, onto: str, target: str = ref) -> str:
        """A commit by someone else on `target`."""
        tree = _git_sync(bare, "rev-parse", f"{onto}^{{tree}}")
        sha = _git_sync(bare, "commit-tree", tree, "-p", onto, "-m", name)
        _git_sync(bare, "update-ref", target, sha)
        return sha

    # A new branch that appears while the checks run.
    await commit("docs: one")
    synced = await sync()
    assert synced["remote_sha"] is None
    theirs = foreign("theirs", "refs/heads/main")
    refused = await publish(synced)
    assert refused["error"]["code"] == "remote_moved"
    assert remote() == theirs
    # The next sync already refuses: those commits are unknown here.
    assert (await sync())["error"]["code"] == "remote_moved"
    _git_sync(bare, "update-ref", "-d", ref)

    # It appears between the host's own look and its push: the lease refuses.
    synced = await sync()
    before_push.append(lambda: foreign("racer", "refs/heads/main"))
    refused = await publish(synced)
    assert refused["error"]["code"] == "remote_moved"
    assert opened == []
    _git_sync(bare, "update-ref", "-d", ref)

    # Unmoved: the exact synced commit is published, and is the next old head.
    synced = await sync()
    assert (await publish(synced))["ok"] is True
    assert remote() == synced["head_sha"]
    published = synced["head_sha"]
    synced = await sync()
    assert synced["remote_sha"] == published
    # A move that drops nothing still is not what the checks were given.
    _git_sync(bare, "update-ref", "-d", ref)
    assert (await publish(synced))["error"]["code"] == "remote_moved"
    _git_sync(bare, "update-ref", ref, published)

    # The base moves, sync rebases, the checks fail (no publish), a fix is committed.
    foreign("base moves", "refs/heads/main", "refs/heads/main")
    first = await sync()
    assert first["rebased"] is True
    assert first["remote_sha"] == published
    fixed = await commit("docs: fix the check")
    # The attempt ends there; the next one has a new relay on the same workspace.
    bridge_dir = reset_git_bridge(group_dir, writable=True)
    assert bridge_dir is not None
    relay = new_relay()
    second = await sync()
    assert (second["rebased"], second["remote_sha"]) == (False, published)
    # The rebase is ours, a foreign commit on the old head is not, fetched or not.
    foreign("late", ref)
    assert (await sync())["error"]["code"] == "remote_moved"
    _git_sync(ws, "fetch", "-q", str(bare), f"+{ref}:refs/remotes/origin/x")
    assert (await sync())["error"]["code"] == "remote_moved"
    _git_sync(bare, "update-ref", ref, published)
    synced = await sync()
    lose_reply = True
    assert (await publish(synced))["ok"] is True
    assert remote() == fixed
    assert _git_sync(ws, "for-each-ref", "refs/argus") == ""
