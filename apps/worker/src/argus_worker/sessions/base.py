"""The seam between the host supervisor and an engine session.

Phase 3c adds the real adapters (Claude, Codex, ...). The loop only sees this
protocol: a session turns the claimed task into a stream of `Directive`s, takes
steers, and swaps accounts in place. `ScriptedSession` is the deterministic fake
the loop tests drive.
"""

import inspect
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from argus_core.accounts import AccountLease
from argus_core.quota import QuotaHit
from argus_core.tasks import ClaimedTask, TaskResult

from argus_worker.integrations.types import McpServerEntry
from argus_worker.sessions.exec import Exec
from argus_worker.sessions.wiring import ProxySettings


@dataclass(frozen=True)
class Directive:
    """One thing the session asks the worker to report.

    `attempt` overrides the fenced attempt, for tests that deliver a reply from a
    stale attempt; the loop sends it as given and relies on the server's fence.
    """

    kind: Literal["complete", "fail", "block", "ask", "quota"]
    text: str = ""  # summary, error, question or quota reason
    result: TaskResult | None = None
    reason: str | None = None  # fail reason or block reason
    options: tuple[str, ...] = ()
    category: Literal["decision", "assistance"] = "decision"
    resource: str | None = None
    until: datetime | None = None
    attempt: int | None = None
    # A quota directive's classification (`argus_core.quota`): the loop reports its
    # reason code and reset provenance with the exhaustion.
    quota: QuotaHit | None = None
    failed_role: Literal["harness", "executor"] = "harness"
    execution_reason: str | None = None


@dataclass(frozen=True)
class Wait:
    """Scripted step: block until `event` is set."""

    event: "EventLike"


class EventLike(Protocol):
    async def wait(self) -> object: ...


@dataclass(frozen=True)
class Call:
    """Scripted step: run a side effect (sync or async) between directives."""

    fn: Callable[[], object | Awaitable[object]]


Step = Directive | Wait | Call | None  # None: the session ends without a directive


class Reporter(Protocol):
    """The slice of the API client an adapter refreshes its credential through."""

    async def refresh_credential(
        self,
        account_id: str,
        *,
        task_id: str,
        attempt: int,
        role: Literal["engine", "executor"],
        force: bool = False,
    ) -> AccountLease: ...


@dataclass(frozen=True)
class PromptContext:
    """What the attempt's preparation adds to the task prompt: lines Argus wrote, and
    knowledge pages, which are untrusted data like the task's own text."""

    lines: tuple[str, ...] = ()
    knowledge: tuple[dict[str, Any], ...] = ()


@dataclass
class SessionContext:
    """What the loop hands a session once the container is up (phase 3c; additive).

    `leases` is keyed by role (`engine`, `executor`). `exec` runs commands in the
    attempt's container. `engines_dir` is where the Argus engine tools live on the
    host, for the files an adapter writes into the container.
    """

    exec: Exec
    leases: dict[str, AccountLease]
    workdir: str
    proxy: ProxySettings = field(default_factory=ProxySettings)
    reporter: Reporter | None = None
    engines_dir: Path | None = None
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    repo_writable: bool = False
    git_bridge_dir: str | None = None
    prompt: PromptContext = field(default_factory=PromptContext)
    # The attempt's integration MCP servers now: a rotation replaces them mid-attempt.
    # Their URLs are grants, so they go in files, never in argv or env.
    mcp_servers: Callable[[], Mapping[str, McpServerEntry]] = dict


@dataclass
class Receipt:
    """Follows one operator steer into a session. The session calls `read` when a turn
    takes the text; the loop sets `cancelled` when the steer is withdrawn first."""

    read: Callable[[], None]
    cancelled: bool = False


class Session(Protocol):
    def attach(self, ctx: SessionContext) -> None:
        """Called once, before `start`, with the attempt's container context."""
        ...

    async def start(self, task: ClaimedTask, env: dict[str, str]) -> None: ...

    async def next_directive(self) -> Directive | None:
        """The next report, or None when the engine ended without one."""
        ...

    async def inject(self, message: str, receipt: Receipt | None = None) -> None:
        """Give the session a message, which may wait for the running turn to end."""
        ...

    async def apply_lease(self, lease: AccountLease) -> None:
        """Switch the running session to another account without restarting it."""
        ...

    async def flush(self) -> None: ...

    async def stop(self) -> None: ...


class SessionFactory(Protocol):
    runtime_providers: list[str]

    def create(self, task: ClaimedTask) -> Session: ...


@dataclass
class ScriptedSession:
    """A `Session` that plays a fixed script and records everything it was told."""

    steps: list[Step]
    started: list[ClaimedTask] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    injected: list[str] = field(default_factory=list)
    leases: list[AccountLease] = field(default_factory=list)
    flushed: int = 0
    stopped: int = 0
    ctx: SessionContext | None = None

    def attach(self, ctx: SessionContext) -> None:
        self.ctx = ctx

    async def start(self, task: ClaimedTask, env: dict[str, str]) -> None:
        self.started.append(task)
        self.env = env

    async def next_directive(self) -> Directive | None:
        while self.steps:
            step = self.steps.pop(0)
            if isinstance(step, Wait):
                await step.event.wait()
            elif isinstance(step, Call):
                out = step.fn()
                if inspect.isawaitable(out):
                    await out
            else:
                return step
        return None

    async def inject(self, message: str, receipt: Receipt | None = None) -> None:
        self.injected.append(message)
        if receipt is not None:
            receipt.read()

    async def apply_lease(self, lease: AccountLease) -> None:
        self.leases.append(lease)

    async def flush(self) -> None:
        self.flushed += 1

    async def stop(self) -> None:
        self.stopped += 1


@dataclass
class ScriptedFactory:
    """Hands out one `ScriptedSession` per claimed task, in order."""

    sessions: list[ScriptedSession]
    runtime_providers: list[str] = field(default_factory=lambda: ["anthropic"])
    created: int = 0

    def create(self, task: ClaimedTask) -> ScriptedSession:
        session = self.sessions[self.created]
        self.created += 1
        return session
