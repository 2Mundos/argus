"""Closing keywords in a PR body (settings spec 3.17, `delivery.pr_body_refs_only`).

GitHub and Gitea close an issue or PR on merge when the body has a closing keyword
before its reference. Keep in step with `closingReference` in
`packages/worker-tools/argus-task.mjs`; both read
`packages/worker-tools/fixtures/pr-body-refs/cases.json`.
"""

import re
from typing import NamedTuple

_CLOSING_REF = re.compile(
    r"\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b(?::[ \t]*|[ \t]+)"
    r"((?:[\w.-]+/[\w.-]+)?#\d+"
    r"|https?://[^\s/]+/[\w.-]+/[\w.-]+/(?:issues|pulls?)/\d+)",
    re.IGNORECASE,
)


class ClosingReference(NamedTuple):
    keyword: str
    ref: str


def closing_reference(body: str) -> ClosingReference | None:
    """The first closing keyword with its issue or PR reference, anywhere in `body`
    (code fences and quotes included), or None."""
    match = _CLOSING_REF.search(body)
    return ClosingReference(match[1], match[2]) if match else None
