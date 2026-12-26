"""Engine account and provider-choice value types (task models spec 3.2).

Kept free of ``argus_api`` imports so ``tasks`` and ``accounts`` can both use
them without an import cycle.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from argus_core.accounts import AccountKind

GOAL_CRITERIA_REVIEW_KIND = "goal_criteria_review"
# Tasks Argus itself requires of the operator: they never spend a paid API key.
_SUBSCRIPTION_KINDS = frozenset({GOAL_CRITERIA_REVIEW_KIND})


def required_credential(task: Mapping[str, Any] | Any) -> str | None:
    """The only account kind that may serve this task row, or None for any
    (account selection spec 3)."""
    return AccountKind.SUBSCRIPTION if task["kind"] in _SUBSCRIPTION_KINDS else None


@dataclass(frozen=True)
class EngineAccount:
    """An engine account as the pin preference sees it: `status` is `usable`
    (available or past its reset, below `max_leases` or held by the caller),
    `exhausted` (held back, or every slot leased out) or `disabled`."""

    id: str
    provider: str
    status: str


@dataclass(frozen=True)
class EngineChoice:
    """The engine role's effective provider set for one task (task models spec 3.2).
    `providers` None means every engine provider; `account` the one account it may
    use; `reason` (`exhausted`, `disabled`, `offline`) is set when a pin fell back."""

    providers: list[str] | None
    account: str | None = None
    reason: str | None = None

    def fits(self, provider: str, account_id: str) -> bool:
        return (self.providers is None or provider in self.providers) and (
            self.account is None or account_id == self.account
        )
