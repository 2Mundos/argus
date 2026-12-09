"""Repository preflight decision logic (port of ``argus-repo-preflight.ts``).

The NanoClaw preflight runs a model-free helper in an ephemeral OneCLI gateway
session and reads a verdict file. The native worker has no OneCLI session, so the
session machinery (``ephemeralSessionRunner``, ``nanoclawPreflightRunner``, the
admin-read assignment verification and the policy-rule re-arm drivers) is not
ported: it is reached through the abstract ``PreflightRunner`` and the callbacks of
``RepositoryPreflightInput``. Everything that decides an outcome is ported:
verdict parsing into closed evidence, outcome classification, the positive
assertion, the executor probe, the re-arm loop with its backoff and budget, and
the evidence event. No text from the child is ever copied: only closed values.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import random as _random
import re
import secrets
import stat
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .git import GitError, GitRunner, default_git
from .repository import (
    normalize_repository_url,
    same_repository_remote,
    verified_canonical_repository_url,
)

PREFLIGHT_TIMEOUT_MS = 90_000
PREFLIGHT_TEARDOWN_STEP_MS = 10_000
PREFLIGHT_TOTAL_MS = PREFLIGHT_TIMEOUT_MS + 6 * PREFLIGHT_TEARDOWN_STEP_MS + 15_000
VERDICT_MAX_BYTES = 64 * 1024
PREFLIGHT_RESULT_FILE = "result.json"
PREFLIGHT_CONTAINER_DIR = "/preflight"

REARM_MAX_ATTEMPTS = 4
REARM_BACKOFF_BASE_MS = 500
REARM_BACKOFF_CAP_MS = 4_000
REARM_WINDOW_MS = 20_000
FAULT_WINDOW_MAX_MS = 3_600_000

PreflightOutcome = Literal[
    "ok",
    "assignment_missing",
    "assignment_unverified",
    "forge_denied",
    "network_failure",
    "unknown",
    "session_failure",
]
PreflightDiagnosis = Literal[
    "none",
    "assignment",
    "missing_injection",
    "injection_unverifiable",
    "injection_evidence_mismatch",
    "forge_denied",
    "unknown_evidence",
    "network",
    "session",
    "session_setup",
    "session_start_denied",
    "session_no_verdict",
    "rearm_failed",
    "rearm_exhausted",
    "rearm_unproven",
]

HELPER_ERROR_CODES: frozenset[str] = frozenset(
    {
        "internal_error",
        "usage",
        "unauthorized",
        "forbidden",
        "not_found",
        "conflict",
        "validation_failed",
        "rate_limited",
        "server_error",
        "network_error",
        "http_error",
        "limit_exceeded",
        "policy_denied",
        "ambiguous",
        "bad_response",
    }
)

RULE_HINTS: Mapping[str, str] = {
    "repository_write_access": (
        "the forge credential for this repository lacks push access; grant write "
        "access or fix the repository assignment"
    ),
    "repository_read_access": (
        "the forge credential for this repository lacks read access; grant read "
        "access or fix the repository assignment"
    ),
    "repository_allowlist": (
        "the repository is not in this worker's repository allowlist; add it to "
        "the worker's repositories"
    ),
    "forge_proxy": (
        "the OneCLI HTTPS proxy is missing or invalid in the preflight session; "
        "check the OneCLI gateway setup"
    ),
}

UNINJECTED_HINT = (
    "the OneCLI gateway attached no credential to the preflight request: its policy "
    "rule for this repository is not materialized; re-apply the repository assignment"
)

DIAGNOSIS_HINTS: Mapping[str, str] = {
    "session_setup": (
        "the preflight session could not be set up (gateway lease, composition or "
        "result directory) before any probe ran; this is not a repository "
        "permission, network or credential-injection result; check the NanoClaw "
        "host and OneCLI gateway logs"
    ),
    "session_start_denied": (
        "the preflight session failed or was refused at startup (the driver or the "
        "environment policy of the composed session) before any probe ran; this is "
        "not a repository permission, network or credential-injection result; the "
        "secret and environment admission policy was not changed: check the host "
        "driver's startup policy and the contributed environment against it"
    ),
    "session_no_verdict": (
        "the preflight session ended without a verdict, so no probe answer exists: "
        "forge permission, network and credential injection are all unknown; check "
        "the session's exit and the host driver logs"
    ),
    "injection_unverifiable": (
        "a 404 with no proof of authentication may be a private repository the "
        "OneCLI gateway attached no credential to; no supported OneCLI evidence "
        "source can tell (independent injection evidence is unavailable), so the "
        "preflight stays fail-closed"
    ),
    "injection_evidence_mismatch": (
        "the independent injection evidence is not about this agent and repository; "
        "it was ignored"
    ),
    "rearm_failed": (
        "re-applying the repository lease failed, so the OneCLI policy rule could "
        "not be republished; check the OneCLI gateway"
    ),
    "rearm_exhausted": (
        f"the OneCLI policy rule stayed unpublished after {REARM_MAX_ATTEMPTS} "
        "re-applications of the repository lease; check the OneCLI gateway"
    ),
    "rearm_unproven": (
        "the probe after re-applying the repository lease did not prove an "
        "authenticated credential"
    ),
}

# Executors whose credential the preflight session can see.
PROBED_EXECUTORS: frozenset[str] = frozenset(
    {"claude", "codex", "agent", "copilot", "agy"}
)

EXECUTOR_PROBE_FAILURES: Mapping[int, str] = {
    78: (
        "no credential reached the session (argus-delegate exit 78, auth_missing): "
        "check the executor account lease and its gateway stub"
    ),
    79: (
        "the provider rejected the credential with 401 or 403 (argus-delegate exit "
        "79, auth_rejected): the account's credential is revoked, expired or not "
        "injected for the provider's host"
    ),
    127: (
        "the executor CLI is not installed in the session image (argus-delegate "
        "exit 127, not_installed)"
    ),
}


@dataclass(frozen=True)
class PreflightChildResult:
    """What the child did: the exit code of PID 1 and the verdict it wrote, if any."""

    exit_code: int
    verdict: Any = None


@dataclass(frozen=True)
class PreflightChildRequest:
    helper: Literal["argus-github-api", "argus-gitea-api", "argus-delegate"]
    repository_url: str
    timeout_ms: int
    executor: str | None = None
    access: Literal["read", "write"] | None = None
    agent_identifier: str | None = None


PreflightRunner = Callable[[PreflightChildRequest], Awaitable[PreflightChildResult]]


@dataclass(frozen=True)
class ProbeEvidence:
    """What the verdict shows, re-read into closed values only."""

    helper_error: str | None
    http_status: int | None
    permissions: Literal["present", "absent", "unknown"]
    push: bool | None
    visibility: Literal["private", "public", "unknown"]
    authentication: Literal["proven", "unknown"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "helper_error": self.helper_error,
            "http_status": self.http_status,
            "permissions": self.permissions,
            "push": self.push,
            "visibility": self.visibility,
            "authentication": self.authentication,
        }


@dataclass(frozen=True)
class CanonicalSpelling:
    """GitHub's own spelling, checked on the host. Never evidence."""

    state: Literal["verified", "rejected", "not_reported"]
    url: str | None = None


@dataclass(frozen=True)
class ProbeAnswer:
    evidence: ProbeEvidence
    canonical: CanonicalSpelling | None = None

    @property
    def authentication(self) -> str:
        return self.evidence.authentication


@dataclass(frozen=True)
class SecretCheck:
    state: str = "missing"
    scope: str = "unlisted"


@dataclass(frozen=True)
class AssignmentAlias:
    rest: SecretCheck
    git: SecretCheck


@dataclass(frozen=True)
class RepositoryAssignmentCheck:
    """An assignment read from the credential gateway (admin reads only)."""

    agent: str
    secret_mode: str
    rest: SecretCheck
    git: SecretCheck
    alias: AssignmentAlias | None = None


@dataclass(frozen=True)
class InjectionEvidence:
    """Independent, exact-agent evidence on whether the gateway injects the credential."""

    state: Literal["unavailable", "missing", "observed", "inconclusive"]
    agent: str | None = None
    repository: str | None = None


InjectionEvidenceSource = Callable[[str, str], Awaitable[InjectionEvidence]]


def _is_record(value: Any) -> bool:
    return isinstance(value, dict)


def describe_failure(verdict: Any, repository: str | None = None) -> str:
    """Why the child failed, as a closed reason; none of the child's free text."""
    if not _is_record(verdict) or not _is_record(verdict.get("error")):
        return "no verdict was written"
    error = verdict["error"]
    code, rule = error.get("code"), error.get("rule")
    if not isinstance(code, str) or code not in HELPER_ERROR_CODES:
        return "helper error of an unknown kind"
    if code != "policy_denied":
        return f"helper error {code}"
    if not isinstance(rule, str) or rule not in RULE_HINTS:
        return f"helper error {code}: rule not reported by the helper"
    hint = (
        UNINJECTED_HINT
        if rule == "repository_write_access"
        and injection_missing(verdict_evidence(verdict))
        else RULE_HINTS[rule]
    )
    where = f" on {repository}" if repository else ""
    return f"helper error {code}: rule {rule}{where}: {hint}"


_NON_PRINTABLE = re.compile(r"[^\x20-\x7e]+")
_URL_USERINFO = re.compile(r"\b([a-z][a-z0-9+.-]*://)[^\s/?#@]*@", re.IGNORECASE)
_PROXY_VAR = re.compile(r"\b((?:https?|all|no)_proxy\s*[=:]\s*)\S+", re.IGNORECASE)
_TOKEN_SHAPES = re.compile(
    r"\b(?:bearer\s+|sk-|eyJ|ghp_|github_pat_)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE
)
_SECRET_ASSIGN = re.compile(
    r"((?:token|secret|password|passwd|pwd|api[_-]?key|authorization)[\"']?\s*[:=]\s*[\"']?)"
    r"[^\s\"',;]+",
    re.IGNORECASE,
)


def safe_text(text: str, max_length: int = 160) -> str:
    """Bounded, printable, credential-scrubbed text for errors not of our making."""
    text = _NON_PRINTABLE.sub(" ", text)
    text = _URL_USERINFO.sub(r"\1[redacted]@", text)
    text = _PROXY_VAR.sub(r"\1[redacted]", text)
    text = _TOKEN_SHAPES.sub("[redacted]", text)
    text = _SECRET_ASSIGN.sub(r"\1[redacted]", text)
    return text[:max_length]


def _one_of(value: Any, allowed: tuple[str, ...], fallback: str) -> Any:
    return value if isinstance(value, str) and value in allowed else fallback


def verdict_evidence(verdict: Any) -> ProbeEvidence | None:
    """The verdict's evidence, or None when there is no verdict. No text is copied."""
    if not _is_record(verdict):
        return None
    ev = verdict.get("evidence")
    ev = ev if isinstance(ev, dict) else {}
    err = verdict.get("error")
    code = err.get("code") if isinstance(err, dict) else None
    status = ev.get("http_status")
    push = ev.get("push") if isinstance(ev.get("push"), bool) else None
    visibility = _one_of(ev.get("visibility"), ("private", "public"), "unknown")
    valid_status = (
        isinstance(status, int)
        and not isinstance(status, bool)
        and 100 <= status <= 599
    )
    return ProbeEvidence(
        helper_error=code
        if isinstance(code, str) and code in HELPER_ERROR_CODES
        else None,
        http_status=status if valid_status else None,
        permissions=_one_of(ev.get("permissions"), ("present", "absent"), "unknown"),
        push=push,
        visibility=visibility,
        # Recomputed, not trusted: only push or a private answer proves a credential.
        authentication="proven"
        if push is True or visibility == "private"
        else "unknown",
    )


def failed_outcome(
    evidence: ProbeEvidence | None,
) -> Literal["forge_denied", "network_failure", "unknown", "session_failure"]:
    if evidence is None:
        return "session_failure"
    match evidence.helper_error:
        case "unauthorized" | "forbidden":
            return "forge_denied"
        case "not_found":
            return "forge_denied" if evidence.authentication == "proven" else "unknown"
        case "network_error":
            return "network_failure"
        case "policy_denied":
            proven = evidence.http_status == 200 and evidence.authentication == "proven"
            return "forge_denied" if proven else "unknown"
        case _:
            return "unknown"


def injection_missing(evidence: ProbeEvidence | None) -> bool:
    """A 200 without a permissions object proves the gateway attached no credential."""
    return (
        evidence is not None
        and evidence.helper_error == "policy_denied"
        and evidence.http_status == 200
        and evidence.permissions == "absent"
        and evidence.authentication == "unknown"
    )


def injection_unproven_not_found(evidence: ProbeEvidence | None) -> bool:
    return (
        evidence is not None
        and evidence.helper_error == "not_found"
        and evidence.http_status == 404
        and evidence.authentication == "unknown"
    )


def preflight_reason(outcome: str) -> str | None:
    if outcome == "ok":
        return None
    if outcome in ("assignment_missing", "assignment_unverified"):
        return "env_repository_unavailable"
    return "env_repository_unreachable"


def diagnosis_of(outcome: str) -> str:
    match outcome:
        case "ok":
            return "none"
        case "assignment_missing" | "assignment_unverified":
            return "assignment"
        case "forge_denied":
            return "forge_denied"
        case "network_failure":
            return "network"
        case "session_failure":
            return "session"
        case _:
            return "unknown_evidence"


class RepositoryPreflightError(Exception):
    """A failed preflight with its outcome; the message is scrubbed and bounded."""

    def __init__(
        self,
        outcome: str,
        message: str,
        evidence: ProbeEvidence | None = None,
        diagnosis: str | None = None,
    ) -> None:
        super().__init__(safe_text(message, 500))
        self.outcome = outcome
        self.evidence = evidence
        self.diagnosis = diagnosis

    @property
    def message(self) -> str:
        return str(self)


def assert_preflight_positive(
    result: PreflightChildResult,
    *,
    provider: str,
    repository: str,
    access: Literal["read", "write"] = "write",
) -> ProbeEvidence:
    """The one positive the preflight accepts; anything else fails closed."""
    verdict = result.verdict
    evidence = verdict_evidence(verdict)

    def fail(message: str, outcome: str | None = None) -> RepositoryPreflightError:
        chosen = outcome or failed_outcome(evidence)
        # No verdict at all says nothing about the forge, the credential or the repo.
        diagnosis = (
            "session_no_verdict"
            if evidence is None and chosen == "session_failure"
            else None
        )
        return RepositoryPreflightError(chosen, message, evidence, diagnosis)

    if result.exit_code != 0:
        raise fail(
            f"the repository preflight session exited with code {result.exit_code} "
            f"({describe_failure(verdict, repository)})"
        )
    if not isinstance(verdict, dict) or verdict.get("ok") is not True:
        raise fail(
            "the repository preflight did not confirm access "
            f"({describe_failure(verdict, repository)})"
        )
    if verdict.get("provider") != provider:
        raise fail(
            f"the repository preflight ran for another provider than {provider}",
            "unknown",
        )
    if verdict.get("repository") != repository:
        raise fail(
            "the repository preflight ran against a different repository", "unknown"
        )
    if access == "write":
        if verdict.get("authenticated") is not True or verdict.get("write") is not True:
            raise fail(
                "the repository preflight did not report authenticated write access "
                "in its verdict",
                "unknown",
            )
    elif verdict.get("read") is not True and verdict.get("write") is not True:
        raise fail(
            "the repository preflight did not report read access in its verdict",
            "unknown",
        )
    if (
        verdict.get("allowlist_refuses_other_host") is not True
        or verdict.get("allowlist_refuses_sibling") is not True
    ):
        raise fail(
            "the repository preflight did not confirm the helper allowlist refusals",
            "unknown",
        )
    assert evidence is not None
    return evidence


def _identity(raw: str) -> str:
    r = normalize_repository_url(raw)
    return f"{r.origin}/{r.owner}/{r.repo}"


async def session_repository_probe(
    run: PreflightRunner,
    repository_url: str,
    allowlist: list[str],
    provider: str,
    *,
    access: Literal["read", "write"] = "write",
    agent_identifier: str | None = None,
    timeout_ms: int = PREFLIGHT_TIMEOUT_MS,
) -> ProbeAnswer:
    """Probe one repository through ``run``; raises ``RepositoryPreflightError``."""
    repository = normalize_repository_url(repository_url)
    if repository.provider != provider:
        raise RepositoryPreflightError(
            "assignment_missing",
            f"the repository is on {repository.provider} but the applied lease is {provider}",
        )
    exact = _identity(repository_url)
    if not any(_identity(entry) == exact for entry in allowlist):
        raise RepositoryPreflightError(
            "assignment_missing", "the repository is not in this worker's allowlist"
        )
    result = await run(
        PreflightChildRequest(
            helper="argus-github-api"
            if repository.provider == "github"
            else "argus-gitea-api",
            repository_url=repository.clone_url,
            timeout_ms=timeout_ms,
            access=access,
            agent_identifier=agent_identifier,
        )
    )
    evidence = assert_preflight_positive(
        result, provider=repository.provider, repository=exact, access=access
    )
    if repository.provider != "github":
        return ProbeAnswer(evidence)
    reported = result.verdict.get("canonical")
    if reported is None:
        return ProbeAnswer(evidence, CanonicalSpelling("not_reported"))
    url = verified_canonical_repository_url(repository.clone_url, reported)
    if url:
        return ProbeAnswer(evidence, CanonicalSpelling("verified", url))
    return ProbeAnswer(evidence, CanonicalSpelling("rejected"))


async def run_executor_preflight(
    run: PreflightRunner,
    executor: str,
    *,
    agent_identifier: str | None = None,
    timeout_ms: int = PREFLIGHT_TIMEOUT_MS,
    account_provider: str | None = None,
) -> dict[str, str] | None:
    """The ``env_executor_auth`` block, or None to proceed. Fails open on a probe error."""
    custom = executor in ("opencode", "dsh") and account_provider == "custom"
    if executor not in PROBED_EXECUTORS and not custom:
        return None
    try:
        result = await run(
            PreflightChildRequest(
                helper="argus-delegate",
                repository_url="",
                executor=executor,
                timeout_ms=timeout_ms,
                agent_identifier=agent_identifier,
            )
        )
    except Exception:
        return None
    why = EXECUTOR_PROBE_FAILURES.get(result.exit_code)
    if why is None:
        return None
    return {
        "reason": "env_executor_auth",
        "error": safe_text(f"executor {executor}: {why}", 1_500),
    }


def rearm_backoff_ms(round_: int, rng: Callable[[], float] = _random.random) -> int:
    """Exponential wait with equal jitter: in [ceiling / 2, ceiling)."""
    ceiling = min(REARM_BACKOFF_CAP_MS, REARM_BACKOFF_BASE_MS * 2 ** max(0, round_ - 1))
    return int(ceiling / 2 + rng() * (ceiling / 2))


def assignment_confirmed(check: RepositoryAssignmentCheck) -> bool:
    def ok(s: SecretCheck) -> bool:
        return s.state == "assigned" and s.scope != "mismatch"

    return (
        check.agent == "found"
        and ok(check.rest)
        and ok(check.git)
        and (check.alias is None or (ok(check.alias.rest) and ok(check.alias.git)))
    )


def _closed_secret(s: SecretCheck) -> dict[str, str]:
    return {
        "state": _one_of(s.state, ("assigned", "unassigned", "missing"), "missing"),
        "scope": _one_of(s.scope, ("match", "mismatch", "unlisted"), "unlisted"),
    }


def closed_assignment(check: RepositoryAssignmentCheck) -> dict[str, Any]:
    out: dict[str, Any] = {
        "source": "onecli_admin_read",
        "read": True,
        "agent": _one_of(check.agent, ("found", "missing"), "missing"),
        "secretMode": _one_of(check.secret_mode, ("selective", "all"), "unknown"),
        "rest": _closed_secret(check.rest),
        "git": _closed_secret(check.git),
    }
    if check.alias:
        out["alias"] = {
            "rest": _closed_secret(check.alias.rest),
            "git": _closed_secret(check.alias.git),
        }
    return out


@dataclass
class RepositoryPreflightInput:
    task_id: str
    attempt: int
    repository_url: str
    access: Literal["read", "write"]
    verify_assignment: Callable[[], Awaitable[RepositoryAssignmentCheck]]
    probe: Callable[[], Awaitable[ProbeAnswer | None]]
    #: The task-scoped repository lease held for this attempt: lease_id, provider, role.
    lease: Mapping[str, Any] | None = None
    rearm: Callable[[], Awaitable[None]] | None = None
    adopt_canonical: Callable[[str], Awaitable[RepositoryAssignmentCheck]] | None = None
    agent_identifier: str | None = None
    injection_evidence: InjectionEvidenceSource | None = None
    backoff: Callable[[int], Awaitable[None]] | None = None
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    #: The wall clock behind the re-arm budget, in milliseconds.
    now_ms: Callable[[], float] = field(default=lambda: time.monotonic() * 1000)
    random: Callable[[], float] = _random.random
    emit: Callable[[dict[str, Any]], Awaitable[Any] | Any] | None = None
    preflight_id: str | None = None


@dataclass
class RepositoryPreflightResult:
    outcome: str
    reason: str | None
    error: str | None
    repository_url: str
    event: dict[str, Any]


@dataclass
class _Round:
    kind: Literal["answer", "probe_failed", "rearm_failed"]
    answer: ProbeAnswer | None = None
    error: BaseException | None = None


# In-flight re-arm rounds by agent and repository; an entry lives until it settles.
_REARM_FLIGHTS: dict[str, asyncio.Future[_Round]] = {}


async def _single_flight(key: str, run: Callable[[], Awaitable[_Round]]) -> _Round:
    flying = _REARM_FLIGHTS.get(key)
    if flying is not None:
        return await asyncio.shield(flying)
    future: asyncio.Future[_Round] = asyncio.get_running_loop().create_future()
    _REARM_FLIGHTS[key] = future
    try:
        future.set_result(await run())
    except BaseException as exc:
        future.set_exception(exc)
        future.exception()  # mark retrieved when nobody else joined
        raise
    finally:
        _REARM_FLIGHTS.pop(key, None)
    return future.result()


async def run_repository_preflight(
    inp: RepositoryPreflightInput,
) -> RepositoryPreflightResult:
    """Confirm the lease and the assignment, then probe, re-arming while the failure
    proves no credential was injected. Fails closed; emits one bounded evidence event."""
    repository = normalize_repository_url(inp.repository_url)

    def host(text: str) -> str:
        return safe_text(text, 200)

    lease = inp.lease or {}
    event: dict[str, Any] = {
        "event": "repository_preflight",
        "preflight_id": inp.preflight_id or secrets.token_hex(8),
        "task_id": safe_text(inp.task_id, 64),
        "attempt": inp.attempt,
        "provider": repository.provider,
        "access": inp.access,
        "outcome": "unknown",
        "lease": {
            "source": "host",
            "held": bool(lease.get("lease_id")),
            "role": lease.get("role") == "repository",
            "provider": lease.get("provider") == repository.provider,
        },
        "assignment": None,
        "target": {
            "source": "host",
            "api_host": host(repository.api_host),
            "api_path": host(f"{repository.api_path}/*"),
            "git_host": host(repository.host),
            "git_path": host(repository.git_path_pattern),
        },
        "probe": None,
        "injection": "unknown",
        "independent_evidence": "not_consulted",
        "diagnosis": "none",
        "canonical": "not_reported"
        if repository.provider == "github"
        else "not_applicable",
        "rearmed": False,
        "rearm_attempts": 0,
        "rearm_window_ms": 0,
        "fault": "none",
    }
    repository_url = inp.repository_url

    async def finish(
        outcome: str, detail: str | None = None, diagnosis: str | None = None
    ) -> RepositoryPreflightResult:
        event["outcome"] = outcome
        if diagnosis:
            event["diagnosis"] = diagnosis
        elif outcome != "ok":
            event["diagnosis"] = diagnosis_of(outcome)
        hint = DIAGNOSIS_HINTS.get(event["diagnosis"])
        if (
            event["diagnosis"] in ("rearm_exhausted", "rearm_unproven")
            and event["injection"] != "observed"
        ):
            event["fault"] = "gateway_policy_publish"
        suffix = f" [{hint}]" if detail is not None and hint and outcome != "ok" else ""
        if detail is not None and event["diagnosis"] == "rearm_exhausted":
            seconds = -(-event["rearm_window_ms"] // 1000)
            suffix += (
                " [the gateway attached no credential; the lease was re-applied "
                f"{event['rearm_attempts']} times within {seconds} seconds; this is a "
                "OneCLI policy-publish fault, not a permission or network problem]"
            )
        if inp.emit is not None:
            # Evidence is best effort; it never changes the outcome.
            with contextlib.suppress(Exception):
                emitted = inp.emit(event)
                if asyncio.iscoroutine(emitted) or isinstance(emitted, asyncio.Future):
                    await emitted
        error = (
            None
            if detail is None
            else f"repository preflight {outcome}: {safe_text(detail, 500)}{suffix}"
        )
        return RepositoryPreflightResult(
            outcome, preflight_reason(outcome), error, repository_url, event
        )

    held = event["lease"]
    if not (held["held"] and held["role"] and held["provider"]):
        return await finish(
            "assignment_missing",
            "no task-scoped repository lease for this provider is held",
        )
    try:
        check = await inp.verify_assignment()
    except Exception:
        event["assignment"] = {"source": "onecli_admin_read", "read": False}
        return await finish(
            "assignment_unverified",
            "the OneCLI repository assignment could not be read",
        )
    event["assignment"] = closed_assignment(check)
    if not assignment_confirmed(check):
        a = event["assignment"]
        who = (
            "lacks a scoped, assigned repository secret"
            if a["agent"] == "found"
            else "is missing"
        )
        return await finish(
            "assignment_missing",
            f"the OneCLI agent {who} (rest {a['rest']['state']}/{a['rest']['scope']}, "
            f"git {a['git']['state']}/{a['git']['scope']})",
        )

    def record(answer: ProbeAnswer | None) -> ProbeAnswer | None:
        if answer is not None:
            event["probe"] = {
                "source": "preflight_session_verdict",
                **answer.evidence.to_dict(),
            }
        event["injection"] = (
            "observed"
            if answer is not None and answer.authentication == "proven"
            else "unknown"
        )
        return answer

    async def probe_once() -> ProbeAnswer | None:
        return record(await inp.probe())

    identity = f"{repository.origin}/{repository.owner}/{repository.repo}"

    async def rearm_authorized(
        failure: RepositoryPreflightError,
    ) -> tuple[bool, str | None]:
        if injection_missing(failure.evidence):
            event["injection"] = "absent"
            return True, None
        if not injection_unproven_not_found(failure.evidence):
            return False, failure.diagnosis or diagnosis_of(failure.outcome)
        agent = inp.agent_identifier
        if not agent or inp.injection_evidence is None:
            event["independent_evidence"] = "unavailable"
            return False, "injection_unverifiable"
        try:
            answer = await inp.injection_evidence(agent, identity)
        except Exception:
            event["independent_evidence"] = "error"
            return False, "injection_unverifiable"
        if answer.state == "unavailable":
            event["independent_evidence"] = "unavailable"
            return False, "injection_unverifiable"
        if answer.agent != agent or answer.repository != identity:
            event["independent_evidence"] = "mismatch"
            return False, "injection_evidence_mismatch"
        if answer.state == "missing":
            event["independent_evidence"] = "missing"
            event["injection"] = "absent"
            return True, None
        event["independent_evidence"] = _one_of(
            answer.state, ("observed", "inconclusive"), "inconclusive"
        )
        return False, "unknown_evidence"

    async def passed(answer: ProbeAnswer | None) -> RepositoryPreflightResult:
        nonlocal repository_url
        canonical = answer.canonical if answer is not None else None
        if canonical is None:
            return await finish("ok")
        if canonical.state != "verified" or canonical.url is None:
            event["canonical"] = canonical.state
            return await finish("ok")
        if canonical.url == inp.repository_url:
            event["canonical"] = "same"
            return await finish("ok")
        if answer is None or answer.authentication != "proven":
            event["canonical"] = "unproven"
            return await finish("ok")
        if inp.adopt_canonical is None:
            event["canonical"] = "verified"
            return await finish("ok")
        event["canonical"] = "adopt_failed"
        try:
            adopted = await inp.adopt_canonical(canonical.url)
        except Exception:
            return await finish(
                "assignment_unverified",
                "re-applying the repository lease with GitHub's spelling could not be confirmed",
            )
        event["assignment"] = closed_assignment(adopted)
        if not assignment_confirmed(adopted):
            return await finish(
                "assignment_missing",
                "the OneCLI agent lacks a scoped, assigned secret for GitHub's spelling "
                "of the repository",
            )
        event["canonical"] = "adopted"
        repository_url = canonical.url
        return await finish("ok")

    try:
        return await passed(await probe_once())
    except RepositoryPreflightError as error:
        failure = error
    except Exception as exc:
        return await finish("session_failure", _message(exc))
    # A session failure never enters the re-arm loop: no probe answer, no credential claim.
    if failure.outcome == "session_failure":
        return await finish(failure.outcome, failure.message, failure.diagnosis)
    if failure.evidence is not None:
        event["probe"] = {
            "source": "preflight_session_verdict",
            **failure.evidence.to_dict(),
        }

    window_start = inp.now_ms()

    def close_window() -> None:
        elapsed = round(inp.now_ms() - window_start)
        event["rearm_window_ms"] = min(FAULT_WINDOW_MAX_MS, max(0, elapsed))

    for round_ in range(1, REARM_MAX_ATTEMPTS + 1):
        if inp.rearm is None:
            return await finish(failure.outcome, failure.message, failure.diagnosis)
        authorized, why = await rearm_authorized(failure)
        if not authorized:
            return await finish(failure.outcome, failure.message, why)
        wait = rearm_backoff_ms(round_, inp.random)
        # A wait that would pass the budget ends the window: exhausted, not a longer storm.
        if inp.now_ms() - window_start + wait > REARM_WINDOW_MS:
            break

        async def attempt(round_: int = round_, wait: int = wait) -> _Round:
            try:
                if inp.backoff is not None:
                    await inp.backoff(round_)
                else:
                    await inp.sleep(wait / 1000)
                assert inp.rearm is not None
                await inp.rearm()
            except Exception:
                return _Round("rearm_failed")
            try:
                return _Round("answer", answer=await inp.probe())
            except Exception as exc:
                return _Round("probe_failed", error=exc)

        if inp.agent_identifier:
            shared = await _single_flight(f"{inp.agent_identifier}|{identity}", attempt)
        else:
            shared = await attempt()
        close_window()
        if shared.kind == "rearm_failed":
            return await finish(failure.outcome, failure.message, "rearm_failed")
        event["rearmed"] = True
        event["rearm_attempts"] = round_
        if shared.kind == "answer":
            record(shared.answer)
            if shared.answer is None or shared.answer.authentication != "proven":
                return await finish(
                    "unknown",
                    "the probe after re-applying the repository lease did not prove a credential",
                    "rearm_unproven",
                )
            return await passed(shared.answer)
        retry = shared.error
        if not isinstance(retry, RepositoryPreflightError):
            return await finish("session_failure", _message(retry))
        if retry.evidence is not None:
            event["probe"] = {
                "source": "preflight_session_verdict",
                **retry.evidence.to_dict(),
            }
        failure = retry
    authorized, why = await rearm_authorized(failure)
    return await finish(
        failure.outcome, failure.message, "rearm_exhausted" if authorized else why
    )


def _message(error: BaseException | None) -> str:
    return safe_text(str(error) if error is not None else "unknown error")


# ---------------------------------------------------------------------------
# Verdict file and scratch helpers (the container side is not ported).
# ---------------------------------------------------------------------------

_RESIDUE_NAME = re.compile(r"^preflight-[0-9a-f]{12}$")


def _plain_owner(uid: int) -> bool:
    me = os.getuid()
    return me == 0 or uid == me


def _read_verdict_sync(directory: Path, name: str) -> Any:
    try:
        dir_stat = os.lstat(directory)
    except OSError:
        return None
    if not stat.S_ISDIR(dir_stat.st_mode) or not _plain_owner(dir_stat.st_uid):
        return None
    file = directory / name
    try:
        before = os.lstat(file)
    except OSError:
        return None
    if (
        not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 1
        or not _plain_owner(before.st_uid)
    ):
        return None
    try:
        fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        after = os.fstat(fd)
        if (
            not stat.S_ISREG(after.st_mode)
            or after.st_size > VERDICT_MAX_BYTES
            or after.st_ino != before.st_ino
            or after.st_dev != before.st_dev
        ):
            return None
        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as handle:
            parsed = json.load(handle)
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)
    return parsed if isinstance(parsed, dict) else None


async def read_verdict_file(
    directory: str | Path, name: str = PREFLIGHT_RESULT_FILE
) -> Any:
    """The verdict file, read without trusting the directory the container wrote to."""
    return await asyncio.to_thread(_read_verdict_sync, Path(directory), name)


def _sweep_sync(
    parent: Path, live: frozenset[str], older_than_ms: float, now_ms: float
) -> list[str]:
    import shutil

    removed: list[str] = []
    try:
        names = os.listdir(parent)
    except OSError:
        return removed
    for name in names:
        if not _RESIDUE_NAME.match(name) or name in live:
            continue
        full = parent / name
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode) or now_ms - st.st_mtime * 1000 < older_than_ms:
            continue
        shutil.rmtree(full, ignore_errors=True)
        removed.append(name)
    return removed


async def sweep_preflight_residue(
    parent: str | Path,
    live: frozenset[str],
    older_than_ms: float,
    now_ms: float | None = None,
) -> list[str]:
    """Remove scratch directories of preflight sessions a crashed host left behind."""
    now = time.time() * 1000 if now_ms is None else now_ms
    return await asyncio.to_thread(_sweep_sync, Path(parent), live, older_than_ms, now)


async def prepare_result_dir(
    directory: str | Path, uid: int = 1000, gid: int | None = None
) -> None:
    """The result directory must be writable by the container's user and nobody else."""

    def run() -> None:
        path = Path(directory)
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
        me = os.getuid()
        if me == uid:
            return
        if me != 0:
            raise PermissionError(
                f"the container user {uid} cannot write the preflight result directory"
            )
        os.chown(path, uid, uid if gid is None else gid)

    await asyncio.to_thread(run)


def proxy_assignment_check(
    lease: Any, repository_url: str
) -> RepositoryAssignmentCheck:
    """Confirm that a proxy-delivered repository lease matches `repository_url`."""
    n = normalize_repository_url(repository_url)
    get = (
        lease.get
        if isinstance(lease, Mapping)
        else lambda k, d=None: getattr(lease, k, d)
    )
    lease_id = get("lease_id")
    provider = get("provider")
    host = str(get("host") or "").lower()
    owner = str(get("owner") or "").lower()
    repo = str(get("repo") or "").lower()
    clone = f"https://{host}/{owner}/{repo}.git" if host and owner and repo else ""
    matched = (
        bool(lease_id)
        and provider == n.provider
        and bool(clone)
        and same_repository_remote(clone, n.clone_url)
    )
    check = SecretCheck(
        "assigned" if matched else "missing", "match" if matched else "mismatch"
    )
    return RepositoryAssignmentCheck(
        agent="found" if lease_id else "missing",
        secret_mode="selective",  # noqa: S106 - a mode name, not a password
        rest=check,
        git=check,
    )


_GIT_AUTH_DENIED = re.compile(
    r"(?:401|403|Authentication failed|could not read Username|repo_scope_denied|denied)",
    re.IGNORECASE,
)


def git_probe_for_proxy(
    repository_url: str,
    *,
    git: GitRunner = default_git,
    cwd: str = ".",
) -> Callable[[], Awaitable[ProbeAnswer | None]]:
    """Probe the forge repository through the proxy-configured `GitRunner`."""
    n = normalize_repository_url(repository_url)

    async def probe() -> ProbeAnswer | None:
        try:
            await git(["ls-remote", "--heads", n.clone_url], cwd, cwd)
        except GitError as err:
            text = err.stderr or str(err)
            if _GIT_AUTH_DENIED.search(text):
                raise RepositoryPreflightError(
                    "forge_denied",
                    text,
                    ProbeEvidence(
                        helper_error="forbidden",
                        http_status=403,
                        permissions="absent",
                        push=False,
                        visibility="unknown",
                        authentication="unknown",
                    ),
                ) from err
            raise RepositoryPreflightError(
                "network_failure",
                text,
                ProbeEvidence(
                    helper_error="network_error",
                    http_status=None,
                    permissions="unknown",
                    push=None,
                    visibility="unknown",
                    authentication="unknown",
                ),
            ) from err
        return ProbeAnswer(
            ProbeEvidence(
                helper_error=None,
                http_status=200,
                permissions="present",
                push=None,
                visibility="unknown",
                authentication="proven",
            )
        )

    return probe
