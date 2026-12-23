"""Delivery policy: ports of the NanoClaw forge-review, merge-auth, git-identity, PR URL
and git-CA tests, plus the proxy-path scoping of git (credential-proxy spec 3.3)."""

import json
import re
from pathlib import Path
from typing import Any

import pytest
from argus_core.accounts import AccountLease
from argus_core.tasks import ClaimedTask
from argus_worker import delivery as d
from argus_worker.hooks import NativeAttemptHooks
from argus_worker.runner import ContainerRunner, ContainerSpec, SpecError
from argus_worker.sessions.engine import build_prompt
from argus_worker.sessions.exec import DockerExec
from worker_support import StubDocker, lease_json, task_json

ROOT = Path(__file__).resolve().parents[3]
CASES = json.loads(
    (ROOT / "packages/worker-tools/fixtures/merge-decision/cases.json").read_text()
)
PROCESS = json.loads(
    (
        ROOT / "packages/worker-tools/fixtures/delivery-process/ci-waiting.json"
    ).read_text()
)
CONTRACT = json.loads(
    (
        ROOT / "packages/worker-tools/fixtures/delivery-process/merge-contract.json"
    ).read_text()
)
SHA = "a" * 40
NAMES = (
    "ARGUS_MERGE_AUTH_KEY",
    "ARGUS_MERGE_AUTH_TASK",
    "ARGUS_MERGE_AUTH_ATTEMPT",
    "ARGUS_MERGE_AUTHORIZED",
)


def task(**over: Any) -> ClaimedTask:
    base: dict[str, Any] = {
        "attempt": 3,
        "deliverable": "pr_merged",
        "required_capabilities": ["repository:write"],
    }
    return ClaimedTask.model_validate(task_json("t1", **(base | over)))


def scope(env: dict[str, str], t: ClaimedTask) -> None:
    d.scope_merge_authorization(env, t, d.task_may_merge(t))


def absent(env: dict[str, str]) -> bool:
    return all(n not in env for n in NAMES)


# -- merge authorization ----------------------------------------------------------------


def test_owner_denial_clears_grants_and_forwards_only_the_denial() -> None:
    env = {"ARGUS_MERGE_AUTHORIZED": "stale", "ARGUS_MERGE_AUTH_KEY": "k"}
    deny = {"input": {"delivery": {"deny_merge": True}}}
    t = task(auto_merge=True, prompt_trust="orchestrator", **deny)
    assert d.task_denies_merge(t)
    d.scope_merge_authorization(env, t, d.task_may_merge(t), d.task_denies_merge(t))
    assert env == {"ARGUS_MERGE_DENIED": "1"}
    d.scope_merge_authorization(env, None, False)
    assert env == {}
    assert not d.task_denies_merge(task(prompt_trust="worker", **deny))
    odd = {"input": {"delivery": {"deny_merge": "true"}}}
    assert not d.task_denies_merge(task(**odd))


def test_issues_key_and_attempt_bound_token() -> None:
    env: dict[str, str] = {}
    scope(env, task(auto_merge=True))
    assert env["ARGUS_MERGE_AUTH_TASK"] == "t1"
    assert env["ARGUS_MERGE_AUTH_ATTEMPT"] == "3"
    key = env["ARGUS_MERGE_AUTH_KEY"]
    assert re.fullmatch(r"[0-9a-f]{64}", key)
    assert env["ARGUS_MERGE_AUTHORIZED"] == d.merge_authorization_token(key, "t1", 3)
    assert env["ARGUS_MERGE_AUTHORIZED"] != d.merge_authorization_token(key, "t1", 4)


def test_issues_for_allow_merge_in_orchestrator_input() -> None:
    env: dict[str, str] = {}
    scope(env, task(input={"delivery": {"allow_merge": True}}))
    assert all(env.get(n) for n in NAMES)


@pytest.mark.parametrize(
    "over",
    [
        {},
        {"auto_merge": True, "deliverable": "pr_open"},
        {"prompt_trust": "worker", "input": {"delivery": {"allow_merge": True}}},
    ],
)
def test_unauthorized_removes_a_preset_bare_value(over: dict[str, Any]) -> None:
    env = {"ARGUS_MERGE_AUTHORIZED": "1"}
    scope(env, task(**over))
    assert absent(env)


def test_never_issues_to_a_read_only_task() -> None:
    read_only = task(auto_merge=True, required_capabilities=["repository:read"])
    assert not d.task_may_merge(read_only)
    assert not d.task_may_merge(task(auto_merge=True, required_capabilities=[]))
    env: dict[str, str] = {}
    scope(env, read_only)
    assert absent(env)


def test_clears_everything_when_the_attempt_ends() -> None:
    env: dict[str, str] = {}
    scope(env, task(auto_merge=True))
    d.scope_merge_authorization(env, None, False)
    assert env == {}


def test_independent_review_binds_pr_and_sha_once_approved() -> None:
    unapproved = task(auto_merge=True, independent_review_required=True)
    assert d.task_authorizes_merge(unapproved)
    assert not d.task_may_merge(unapproved)
    env: dict[str, str] = {}
    scope(env, unapproved)
    assert absent(env)

    approved = task(
        auto_merge=True,
        independent_review_required=True,
        independent_review_approved_pr="https://github.com/acme/widget/pull/450",
        independent_review_approved_head=SHA,
    )
    assert d.task_may_merge(approved)
    scope(env, approved)
    assert env["ARGUS_MERGE_APPROVED_PR"] == "450"
    assert env["ARGUS_MERGE_APPROVED_SHA"] == SHA
    assert env["ARGUS_MERGE_AUTHORIZED"] == d.merge_authorization_token(
        env["ARGUS_MERGE_AUTH_KEY"], "t1", 3, ("450", SHA)
    )


@pytest.mark.parametrize("may_merge", [True, False])
async def test_the_issued_env_passes_the_container_and_exec_credential_checks(
    may_merge: bool,
) -> None:
    """The worker mints `ARGUS_MERGE_AUTH_KEY` itself, so its own credential check must
    let it through, and only while the value is not a secret the host holds."""
    connect = "http://agent-1:connect-pw@172.17.0.1:10256"
    t = task(
        auto_merge=may_merge,
        project_repository="https://github.com/acme/widget",
        git_identity={"name": "A", "email": "a@example.com"},
    )
    hooks = NativeAttemptHooks(None, group_dir="/g", git_ca_path="/ca.pem")  # type: ignore[arg-type] — hooks need no API client to build the env
    env: dict[str, str] = {}
    lease = AccountLease.model_validate(lease_json(connect_url=connect))
    hooks.container_env(t, env, {"engine": lease})
    assert absent(env) is not may_merge

    docker = StubDocker()
    spec = ContainerSpec("c1", "agent:1", "inst-1", "t1", env)
    await ContainerRunner(docker, "inst-1", forbidden_values=["host"]).start(spec)
    await DockerExec(
        docker, "c1", forbidden_values=["host", connect], proxy_urls=[connect]
    ).run(["true"], env=env)
    want = {f"{n}={env[n]}" for n in NAMES if may_merge}
    launched, execed = docker.calls
    for args in (launched, execed):
        assert {a for a in args if a.startswith(NAMES)} == want

    if may_merge:
        held = [env["ARGUS_MERGE_AUTH_KEY"]]
        with pytest.raises(SpecError, match="a secret the host holds"):
            await ContainerRunner(docker, "inst-1", forbidden_values=held).start(spec)
        with pytest.raises(SpecError, match="a secret the host holds"):
            await DockerExec(docker, "c1", forbidden_values=held).run(["true"], env=env)
        assert docker.calls == [launched, execed]


def test_token_formula_is_pinned() -> None:
    import hashlib
    import hmac

    want = hmac.new(b"k", b"merge:t:2:review:7:" + SHA.encode(), hashlib.sha256)
    assert d.merge_authorization_token("k", "t", 2, ("#7", SHA.upper())) == (
        want.hexdigest()
    )


@pytest.mark.parametrize("case", CASES["merge"], ids=lambda c: c["name"])
def test_merge_decision_cases_shared_with_the_api(case: dict[str, Any]) -> None:
    t = task(**case["task"])
    assert d.task_authorizes_merge(t) is case["authorized"]
    assert d.task_may_merge(t) is case["may_merge"]


def test_odd_values_through_plain_mappings() -> None:
    odd = {"deliverable": "pr_merged", "auto_merge": "true"}
    assert not d.task_authorizes_merge(odd)
    assert not d.task_authorizes_merge({"input": {"delivery": [True]}})


# -- forge review -----------------------------------------------------------------------


@pytest.mark.parametrize("case", CASES["review"], ids=lambda c: c["name"])
def test_forge_review_policy_cases(case: dict[str, Any]) -> None:
    t = task(forge_agentic_review_required=case["forge_agentic_review_required"])
    assert d.forge_review_policy(t) == case["policy"]


@pytest.mark.parametrize("value", [None, "false", 0, "off"])
def test_odd_forge_review_values_stay_required(value: object) -> None:
    assert d.forge_review_policy({"forge_agentic_review_required": value}) == "required"
    assert d.forge_review_policy({}) == "required"


def test_scope_forge_review_and_prompt_lines() -> None:
    env: dict[str, str] = {}
    d.scope_forge_review(env, {"forge_agentic_review_required": False})
    assert env["ARGUS_FORGE_REVIEW"] == "off"
    off = d.forge_review_lines({"forge_agentic_review_required": False})
    assert "not required" in off[0]
    d.scope_forge_review(env, {})
    assert env["ARGUS_FORGE_REVIEW"] == "required"
    assert "required by this project's policy" in d.forge_review_lines({})[0]
    d.scope_forge_review(env, None)
    assert env == {}


def test_review_before_pr_only_for_explicit_true() -> None:
    env: dict[str, str] = {}
    for value, want in ((True, "on"), (False, "off"), ("true", "off"), (None, "off")):
        d.scope_review_before_pr(env, {"review_before_pr": value})
        assert env["ARGUS_REVIEW_BEFORE_PR"] == want
        assert bool(d.review_before_pr_lines({"review_before_pr": value})) is (
            value is True
        )
    d.scope_review_before_pr(env, None)
    assert env == {}


def test_pr_body_refs_only_only_for_explicit_true() -> None:
    env: dict[str, str] = {}
    for value, want in ((True, "on"), (False, "off"), ("true", "off"), (None, "off")):
        task = {"pr_body_refs_only": value}
        d.scope_pr_body_refs_only(env, task)
        assert env["ARGUS_PR_BODY_REFS_ONLY"] == want
        assert bool(d.pr_body_refs_only_lines(task)) is (value is True)
    d.scope_pr_body_refs_only(env, None)
    assert env == {}


# -- delivery process -------------------------------------------------------------------


def test_process_lines_match_the_shared_fixture() -> None:
    assert d.process_lines(PROCESS["process"]) == PROCESS["lines"]
    assert d.process_lines(None)[0].startswith("Delivery process: not read yet")


def test_process_file_round_trip(tmp_path: Path) -> None:
    d.write_process_file(tmp_path, "t1", 2, PROCESS["process"])
    d.write_process_file(tmp_path, "t1", 3, PROCESS["process"])
    body = json.loads((tmp_path / d.PROCESS_FILE).read_text())
    assert (body["task_id"], body["attempt"]) == ("t1", 3)
    assert [p.name for p in tmp_path.iterdir()] == [d.PROCESS_FILE]
    d.clear_process_file(tmp_path)
    d.clear_process_file(tmp_path)
    assert list(tmp_path.iterdir()) == []


# -- git identity and command guard -----------------------------------------------------

POOL = {
    "ARGUS_GIT_AUTHOR_NAME": "Pool",
    "ARGUS_GIT_AUTHOR_EMAIL": "pool@example.invalid",
}
IDENTITY = d.GitIdentity("Project Dev", "dev@example.invalid")


def test_task_identity_wins_and_pool_is_restored() -> None:
    env = dict(POOL)
    pool = d.pool_git_identity(env)
    d.scope_git_identity(env, pool, IDENTITY)
    assert env["ARGUS_GIT_AUTHOR_NAME"] == "Project Dev"
    assert env["ARGUS_GIT_AUTHOR_EMAIL"] == "dev@example.invalid"
    d.scope_git_identity(env, pool, None)
    assert env == POOL


def test_identity_stays_unset_when_neither_carries_one() -> None:
    env: dict[str, str] = {}
    pool = d.pool_git_identity(env)
    d.scope_git_identity(env, pool, IDENTITY)
    d.scope_git_identity(env, pool, None)
    assert env == {}


@pytest.mark.parametrize(
    "raw",
    [None, {}, {"name": "A"}, {"name": " ", "email": "a@b"}, {"name": "A", "email": 3}],
)
def test_incomplete_claimed_identity_is_none(raw: object) -> None:
    assert d.claimed_git_identity(raw) is None


def test_complete_claimed_identity() -> None:
    got = d.claimed_git_identity({"name": " A ", "email": "a@b"})
    assert got == d.GitIdentity("A", "a@b")


def test_command_guard() -> None:
    env: dict[str, str] = {}
    d.scope_command_guard(env, None, False)
    assert env["ARGUS_COMMAND_GUARD"] == "off"
    d.scope_command_guard(env, None, None)
    assert "ARGUS_COMMAND_GUARD" not in env


@pytest.mark.parametrize("enabled", [True, None])
def test_command_guard_unchanged_otherwise(enabled: object) -> None:
    env = {"ARGUS_COMMAND_GUARD": "on"}
    d.scope_command_guard(env, "on", enabled)
    assert env["ARGUS_COMMAND_GUARD"] == "on"
    bare: dict[str, str] = {}
    d.scope_command_guard(bare, None, enabled)
    assert bare == {}


# -- pull request URLs ------------------------------------------------------------------


def test_pull_requests_of_the_task_repository_once_each() -> None:
    repo = "https://git.example.test/org/repo.git"
    text = (
        "Opened https://git.example.test/org/repo/pulls/7. Also "
        "(https://git.example.test/org/repo/pulls/7?x=1), "
        "https://git.example.test/org/repo-fork/pulls/8 "
        "https://git.example.test/org/repo/issues/9 "
        "https://evil.test/org/repo/pulls/10 "
        "https://git.example.test/org/repo/pull/11/"
    )
    assert d.pull_requests_of(repo, text) == [
        {"number": 7, "url": "https://git.example.test/org/repo/pulls/7"},
        {"number": 11, "url": "https://git.example.test/org/repo/pull/11"},
    ]
    assert d.pull_requests_of(None, "https://git.example.test/org/repo/pulls/7") == []


def test_pull_requests_match_any_casing() -> None:
    got = d.pull_requests_of(
        "https://github.com/2mundos/argus",
        "Opened https://github.com/2Mundos/argus/pull/255 and "
        "https://github.com/2Mundos/argus-x/pull/3",
    )
    assert got == [{"number": 255, "url": "https://github.com/2Mundos/argus/pull/255"}]


# -- git CA and proxy scoping -----------------------------------------------------------


def test_git_ssl_ca_info_mirrors_the_combined_bundle() -> None:
    env = {"SSL_CERT_FILE": "/tmp/combined-ca.pem"}
    d.apply_git_ssl_ca_info(env, "/tmp/proxy-ca.pem")
    assert env["GIT_SSL_CAINFO"] == "/tmp/combined-ca.pem"


def test_git_ssl_ca_info_falls_back_to_the_proxy_ca() -> None:
    env: dict[str, str] = {}
    d.apply_git_ssl_ca_info(env, "/tmp/proxy-ca.pem")
    assert env["GIT_SSL_CAINFO"] == "/tmp/proxy-ca.pem"


REPO = "https://github.com/Acme/Widget.git"
PROXY = "http://lease:opaque@127.0.0.1:8123"


def test_git_proxy_replaces_raw_tokens_with_the_opaque_proxy() -> None:
    env = {"GITHUB_TOKEN": "ghp_raw", "GH_TOKEN": "x", "GIT_ASKPASS": "/bin/a"}
    d.scope_git_proxy(env, proxy_url=PROXY, ca_path="/ca.pem", repository=REPO)
    assert env == {
        "HTTPS_PROXY": PROXY,
        "GIT_HTTP_PROXY_AUTHMETHOD": "basic",
        "GIT_TERMINAL_PROMPT": "0",
        "NODE_USE_ENV_PROXY": "1",
        "GIT_SSL_CAINFO": "/ca.pem",
    }
    assert "ghp_raw" not in json.dumps(env)


@pytest.mark.parametrize(
    "kw",
    [
        {"proxy_url": None, "ca_path": "/ca.pem", "repository": REPO},
        {"proxy_url": PROXY, "ca_path": None, "repository": REPO},
        {"proxy_url": PROXY, "ca_path": "/ca.pem", "repository": None},
        {"proxy_url": PROXY, "ca_path": "/ca.pem", "repository": "ssh://x/y"},
    ],
)
def test_git_proxy_fails_closed(kw: dict[str, Any]) -> None:
    env = {"HTTPS_PROXY": "stale", "GITHUB_TOKEN": "t", "GIT_SSL_CAINFO": "/old"}
    d.scope_git_proxy(env, **kw)
    assert env == {}


def test_git_proxy_rejects_a_non_http_proxy() -> None:
    with pytest.raises(ValueError, match="http"):
        d.scope_git_proxy({}, proxy_url="socks5://h:1", ca_path="/c", repository=REPO)


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com/acme/widget",
        "https://GitHub.com/ACME/Widget.git",
    ],
)
def test_remote_of_the_task_repository_is_allowed(remote: str) -> None:
    allowed = d.check_git_remote(REPO, remote)
    assert allowed.url == "https://github.com/acme/widget"


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com/acme/other",
        "https://github.com/evil/widget",
        "https://evil.test/acme/widget",
        "https://github.com/acme/widget/extra",
        "https://user:pw@github.com/acme/widget",
        "ssh://git@github.com/acme/widget",
        "not a url",
    ],
)
def test_remote_outside_the_task_repository_is_refused(remote: str) -> None:
    with pytest.raises(d.RepositoryScopeError):
        d.check_git_remote(REPO, remote)


def test_no_task_repository_refuses_every_remote() -> None:
    with pytest.raises(d.RepositoryScopeError):
        d.check_git_remote(None, REPO)


def test_redact_proxy_url_hides_the_credential() -> None:
    assert d.redact_proxy_url(PROXY) == "http://***@127.0.0.1:8123"
    assert d.redact_proxy_url("http://127.0.0.1:8123") == "http://127.0.0.1:8123"


# -- deliverable and merge prompt contract (parity with NanoClaw) -----------------------


@pytest.mark.parametrize("case", CONTRACT["cases"], ids=lambda c: c["name"])
def test_native_prompt_matches_nanoclaw_merge_contract_fixture(
    case: dict[str, Any],
) -> None:
    t = task(**case["task"])
    assert d.deliverable_lines(t) == case["deliverable_lines"]
    assert d.grant_lines(t) == [case["grant_line"]]
    prompt = build_prompt(t)
    for line in case["deliverable_lines"]:
        assert line in prompt
    assert case["grant_line"] in prompt
    assert "You must merge it yourself" not in prompt


def test_native_prompt_repository_delivery_path_and_merge_precedence() -> None:
    auto_t = task(
        deliverable="pr_merged",
        auto_merge=True,
        project_repository="https://github.com/acme/widget.git",
        required_capabilities=["repository:write"],
    )
    prompt = build_prompt(auto_t)
    assert "argus-task deliver, argus-task wait merge --pr N" in prompt
    assert "`argus-task merge --pr N` is also available" in prompt
    assert "unless the task's own instructions say you must not merge" in prompt
    assert "argus-task deliver, argus-task merge --pr N" not in prompt
    assert "This task explicitly authorizes merge" in prompt
    assert "PUT /pulls/N/merge" in prompt

    denied_t = task(
        deliverable="pr_merged",
        auto_merge=True,
        prompt_trust="orchestrator",
        input={"delivery": {"deny_merge": True}},
        project_repository="https://github.com/acme/widget.git",
        required_capabilities=["repository:write"],
    )
    denied_prompt = build_prompt(denied_t)
    assert "argus-task merge --pr N" not in denied_prompt
    assert "The owner explicitly denied merge for this task" in denied_prompt

    not_auth_t = task(
        deliverable="pr_merged",
        auto_merge=False,
        project_repository="https://github.com/acme/widget.git",
        required_capabilities=["repository:write"],
    )
    not_auth_prompt = build_prompt(not_auth_t)
    assert "argus-task merge --pr N" not in not_auth_prompt
    assert "Do not merge pull requests unless" in not_auth_prompt


def test_process_lines_render_merge_authorized_as_allowed_not_required() -> None:
    proc = CONTRACT["cases"][0]["task"]["delivery_process"]
    lines = d.process_lines(proc)
    assert (
        "  7. merge: required, pending (current): merge_authorized_by_global (allowed, not required)"
        in lines
    )
    assert (
        "Next action: merge (worker) on merge: merge_authorized_by_global (allowed, not required)"
        in lines
    )


def test_a_task_without_repository_write_is_told_how_to_hand_back_a_patch() -> None:
    read_only = build_prompt(task(required_capabilities=[]))
    assert "argus-task attach --diff origin/<base>" in read_only
    assert "There is no `send_file` or `send_message` tool" in read_only
    writable = build_prompt(task(required_capabilities=["repository:write"]))
    assert d.HANDOFF_LINE not in writable


@pytest.mark.parametrize(
    ("over", "noop", "routine"),
    [
        ({"deliverable": "pr_merged", "allow_noop": True}, True, False),
        ({"deliverable": "pr_merged"}, False, False),
        ({"deliverable": "response", "allow_noop": True}, False, False),
        ({"deliverable": "response", "input": {"routine": {"id": "r"}}}, False, True),
    ],
)
def test_structured_reports_are_explained_only_to_the_tasks_that_use_them(
    over: dict[str, Any], noop: bool, routine: bool
) -> None:
    prompt = build_prompt(task(**over))
    assert ("Exception (allow_noop" in prompt) is noop
    assert ("`data.findings` is always present" in prompt) is routine
