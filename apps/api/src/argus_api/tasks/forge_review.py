"""Forge review evidence for queue dispatch and the last check before each merge."""

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

Read = Callable[[str], Awaitable[Any]]
PAGE = 50
MAX_PAGES = 40


async def pages(read: Read, path: str, github: bool) -> list[dict[str, Any]] | None:
    """The whole list, or None when it could not be read to its end."""
    size = "per_page" if github else "limit"
    rows: list[dict[str, Any]] = []
    last = None
    for page in range(1, MAX_PAGES + 1):
        items = await read(f"{path}?{size}={PAGE}&page={page}")
        if not isinstance(items, list) or any(not isinstance(i, dict) for i in items):
            return None
        # A server may cap a page below what was asked, so a short page is not the end.
        # Gitea ignores the page of an issue's comments: the same page again is the end.
        if not items or items == last:
            return rows
        rows.extend(items)
        last = items
    return None


@dataclass(frozen=True)
class Reviews:
    total: int
    for_head: int
    approved_by: list[str]
    changes_requested: bool


def _order(item: dict[str, Any]) -> tuple[str, int]:
    date = item.get("submitted_at") or item.get("updated_at") or item.get("created_at")
    number = item.get("id")
    return str(date or ""), number if isinstance(number, int) else 0


def reviews(
    items: list[dict[str, Any]] | None, head: str, author: str
) -> Reviews | None:
    """The latest decisive review per login. An unresolved objection survives a push."""
    if items is None:
        return None
    last: dict[str, str] = {}
    matching = 0
    for item in sorted(items, key=_order):
        user = item.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        state = item.get("state")
        if not isinstance(login, str) or not login or not isinstance(state, str):
            return None
        login = login.lower()
        commit = item.get("commit_id")
        exact = isinstance(commit, str) and commit.lower() == head
        matching += int(exact)
        if item.get("dismissed") is True or state == "DISMISSED":
            continue
        if state in ("REQUEST_CHANGES", "CHANGES_REQUESTED"):
            last[login] = "changes"
        elif state == "APPROVED":
            last[login] = "approved" if exact and login != author.lower() else "other"
    return Reviews(
        len(items),
        matching,
        [name for name, state in last.items() if state == "approved"],
        "changes" in last.values(),
    )


# The worker's parseReviewComment formats, requiring the complete head for landing.
_METADATA = re.compile(r"<!--\s*agentic-review-metadata:\s*(.*?)-->", re.I | re.S)
_HEAD = re.compile(
    r"\b(?:head(?:[\s_-]*(?:sha|commit))?|reviewed[\s_-]*(?:head|commit|sha)|commit(?:[\s_-]*sha)?|sha)"
    r"\b[^0-9a-f\n]{0,24}\b([0-9a-f]{40,64})\b",
    re.I,
)
_COUNTS = (
    r"\bfindings?[\s_-]*count\s*[:=]\s*([0-9]+)",
    r"\bfindings?\s*(?::|=|\()\s*([0-9]+)",
    r"\b([0-9]+)\s+(?:[a-z0-9-]+\s+)?findings?\b",
)


def findings(comments: list[dict[str, Any]], head: str) -> int | None:
    """Unknown when no agentic report for this head has a readable count."""
    for comment in sorted(comments, key=_order, reverse=True):
        body = comment.get("body")
        if not isinstance(body, str) or not re.search(
            r"agentic[\s_-]*review", body, re.I
        ):
            continue
        if match := _METADATA.search(body):
            try:
                data = json.loads(match[1])
            except ValueError:
                return None
            if not isinstance(data, dict):
                return None
            if str(data.get("head_sha")).lower() != head:
                continue
            count = data.get("finding_count")
            return count if type(count) is int and count >= 0 else None
        text = re.sub(r"[*_`]", "", body)
        match = _HEAD.search(text)
        if not match or match[1].lower() != head:
            continue
        for pattern in _COUNTS:
            if value := re.search(pattern, text, re.I):
                return int(value[1]) if len(value[1]) < 10 else None
        return (
            0
            if re.search(r"\bno\s+(?:new\s+|open\s+)?findings\b", text, re.I)
            else None
        )
    return None
