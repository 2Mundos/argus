"""Deterministic Markdown section slicing, criterion extraction and diffing
(docs/specs/goals.spec.md 3.1). Frontmatter status parsing matches
`scripts/check_specs.py` (project-specs spec 3.3).

Runs with no model call so spec and text drafts work with the orchestrator
disabled.
"""

from __future__ import annotations

import datetime as dt
import difflib
import re
from dataclasses import dataclass

from argus_core.goals import CriterionInput, ProjectSpecStatus

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_CHECKLIST_RE = re.compile(r"^\s*[-*+]\s+\[([ xX])\]\s+(.+?)\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+(.+?)\s*$")
_SECTION_NUM_RE = re.compile(r"^§?\s*(\d+(?:\.\d+)*)\b")
_MAX_PROPOSED = 25
_FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n", re.S)
_SPEC_STATUSES = frozenset(
    s.value for s in ProjectSpecStatus if s is not ProjectSpecStatus.UNKNOWN
)
_FRONTMATTER_FIELDS = ("status", "created", "updated")


@dataclass(frozen=True)
class MarkdownHeading:
    level: int
    title: str
    start_line: int  # 1-based inclusive
    end_line: int  # 1-based inclusive


@dataclass(frozen=True)
class SpecFrontmatter:
    """Parsed status metadata. `body` is the Markdown after a fenced header."""

    status: ProjectSpecStatus | None
    created: str | None
    updated: str | None
    body: str
    had_frontmatter: bool


def is_status_document(path: str) -> bool:
    """True for `*.spec.md` and `*.draft.md` (project-specs spec 3.3)."""
    lower = path.lower()
    return lower.endswith((".spec.md", ".draft.md"))


def parse_frontmatter(text: str) -> tuple[dict[str, str] | None, str, bool]:
    """Split a leading YAML fence. Returns (meta, body, had_frontmatter).

    The parser is dependency-free and matches `scripts/check_specs.py`.
    """
    match = _FRONTMATTER.match(text)
    if not match:
        return None, text, False
    meta: dict[str, str] = {}
    for line in match.group(1).splitlines():
        key, sep, value = line.partition(":")
        if sep:
            meta[key.strip()] = value.split("#", 1)[0].strip()
    return meta, text[match.end() :], True


def _frontmatter_date(value: str | None) -> str | None:
    try:
        return dt.date.fromisoformat(value or "").isoformat()
    except ValueError:
        return None


def spec_frontmatter(path: str, text: str) -> SpecFrontmatter:
    """Status metadata for one listed file, stripping a fenced header from `body`."""
    meta, body, had = parse_frontmatter(text)
    if not is_status_document(path):
        return SpecFrontmatter(None, None, None, body if had else text, had)
    created = _frontmatter_date(meta.get("created") if meta else None)
    updated = _frontmatter_date(meta.get("updated") if meta else None)
    status_raw = meta.get("status") if meta else None
    valid = (
        meta is not None
        and all(field in meta for field in _FRONTMATTER_FIELDS)
        and status_raw in _SPEC_STATUSES
        and created is not None
        and updated is not None
    )
    if not valid:
        return SpecFrontmatter(
            ProjectSpecStatus.UNKNOWN,
            created,
            updated,
            body if had else text,
            had,
        )
    return SpecFrontmatter(
        ProjectSpecStatus(status_raw),
        created,
        updated,
        body,
        True,
    )


def strip_frontmatter(text: str) -> str:
    """Markdown body with a leading YAML fence removed when present."""
    _, body, had = parse_frontmatter(text)
    return body if had else text


@dataclass(frozen=True)
class SpecSlice:
    excerpt: str
    section_label: str | None
    excluded_sections: list[str]
    proposed_criteria: list[CriterionInput]
    error: str | None = None


def parse_headings(markdown: str) -> list[MarkdownHeading]:
    """Parse ATX headings outside fenced code blocks with 1-based line ranges."""
    lines = markdown.splitlines()
    raw: list[tuple[int, str, int]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for idx, line in enumerate(lines, start=1):
        m_fence = _FENCE_RE.match(line)
        if m_fence:
            marker = m_fence.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
            continue
        if in_fence:
            continue
        m_head = _HEADING_RE.match(line)
        if m_head:
            raw.append((len(m_head.group(1)), m_head.group(2).strip(), idx))

    total = len(lines)
    headings: list[MarkdownHeading] = []
    for i, (level, title, start) in enumerate(raw):
        end = total
        for next_level, _, next_start in raw[i + 1 :]:
            if next_level <= level:
                end = next_start - 1
                break
        headings.append(MarkdownHeading(level, title, start, max(start, end)))
    return headings


def _matches_section(heading: MarkdownHeading, query: str) -> bool:
    q = query.strip().lstrip("§").strip()
    if not q:
        return False
    title_low = heading.title.lower()
    q_low = q.lower()
    if title_low == q_low:
        return True
    # Match numeric section prefixes like "3", "3.2", "§3.2" against "3.2 Show..."
    m_q = _SECTION_NUM_RE.match(q)
    m_h = _SECTION_NUM_RE.match(heading.title)
    if m_q and m_h and m_q.group(1) == m_h.group(1):
        return True
    return q_low in title_low


def slice_spec(markdown: str, section: str | None = None) -> SpecSlice:
    """Slice a Markdown document to `section` (or the whole document), list
    excluded sections, and propose initial criteria deterministically."""
    lines = markdown.splitlines()
    headings = parse_headings(markdown)

    if section and section.strip():
        chosen = next(
            (h for h in headings if _matches_section(h, section)),
            None,
        )
        if chosen is None:
            available = ", ".join(h.title for h in headings[:8]) or "none"
            return SpecSlice(
                excerpt="",
                section_label=section.strip(),
                excluded_sections=[],
                proposed_criteria=[],
                error=(
                    f"section '{section.strip()}' was not found in the spec"
                    f" (headings: {available})"
                ),
            )
        start, end = chosen.start_line, chosen.end_line
        excerpt = "\n".join(lines[start - 1 : end]).strip()
        excluded = [
            h.title for h in headings if h.end_line < start or h.start_line > end
        ]
        # Keep top-level / sibling excluded headings readable and bounded.
        min_level = min((h.level for h in headings if h.title in excluded), default=1)
        excluded_top = [
            h.title
            for h in headings
            if (h.end_line < start or h.start_line > end)
            and h.level <= max(min_level, chosen.level)
        ]
        section_label = chosen.title
        base_line = start
    else:
        excerpt = markdown.strip()
        excluded_top = []
        section_label = headings[0].title if headings else None
        base_line = 1

    proposed = extract_criteria(excerpt, base_line=base_line, default_ref=section_label)
    return SpecSlice(
        excerpt=excerpt,
        section_label=section_label,
        excluded_sections=excluded_top[:50],
        proposed_criteria=proposed,
    )


def extract_criteria(
    excerpt: str, *, base_line: int = 1, default_ref: str | None = None
) -> list[CriterionInput]:
    """Deterministically extract candidate criteria from Markdown checklists,
    bullet requirements, or subheadings."""
    lines = excerpt.splitlines()
    checklist: list[tuple[int, str, str | None]] = []
    bullets: list[tuple[int, str, str | None]] = []
    subheadings: list[tuple[int, str]] = []

    current_heading = default_ref
    in_fence = False
    for offset, line in enumerate(lines):
        lineno = base_line + offset
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m_head = _HEADING_RE.match(line)
        if m_head:
            title = m_head.group(2).strip()
            current_heading = title
            if offset > 0:
                subheadings.append((lineno, title))
            continue
        m_check = _CHECKLIST_RE.match(line)
        if m_check:
            checklist.append((lineno, _clean_text(m_check.group(2)), current_heading))
            continue
        m_bullet = _BULLET_RE.match(line)
        if m_bullet:
            text = _clean_text(m_bullet.group(1))
            if len(text) >= 12:
                bullets.append((lineno, text, current_heading))

    criteria: list[CriterionInput] = []
    if checklist:
        for idx, (lineno, text, heading) in enumerate(checklist[:_MAX_PROPOSED], 1):
            criteria.append(
                CriterionInput(
                    id=f"c{idx}",
                    outcome=text[:500],
                    evidence_requirement="Verified test, artifact, or review proving this item",
                    source_ref=_fmt_ref(heading, lineno),
                    human_only=False,
                )
            )
    elif bullets:
        for idx, (lineno, text, heading) in enumerate(bullets[:_MAX_PROPOSED], 1):
            criteria.append(
                CriterionInput(
                    id=f"c{idx}",
                    outcome=text[:500],
                    evidence_requirement="Verified test, artifact, or review matching the cited requirement",
                    source_ref=_fmt_ref(heading, lineno),
                    human_only=False,
                )
            )
    elif subheadings:
        for idx, (lineno, title) in enumerate(subheadings[:_MAX_PROPOSED], 1):
            criteria.append(
                CriterionInput(
                    id=f"c{idx}",
                    outcome=f"Satisfy section: {title}"[:500],
                    evidence_requirement="Observable evidence covering this section",
                    source_ref=_fmt_ref(title, lineno),
                    human_only=False,
                )
            )
    elif excerpt.strip():
        first_line = next(
            (ln.strip().lstrip("# ").strip() for ln in lines if ln.strip()),
            "Deliver the specified outcome",
        )
        criteria.append(
            CriterionInput(
                id="c1",
                outcome=first_line[:500],
                evidence_requirement="Observable proof establishing the outcome",
                source_ref=_fmt_ref(default_ref, base_line),
                human_only=False,
            )
        )
    return criteria


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().replace("**", "")).strip()


def _fmt_ref(heading: str | None, lineno: int) -> str:
    if heading:
        return f"{heading[:160]} (L{lineno})"
    return f"L{lineno}"


def unified_diff(
    pinned: str, latest: str, *, from_label: str, to_label: str, max_chars: int = 32_000
) -> str:
    """Bounded unified diff between pinned and latest excerpts."""
    diff_lines = list(
        difflib.unified_diff(
            pinned.splitlines(),
            latest.splitlines(),
            fromfile=from_label,
            tofile=to_label,
            lineterm="",
        )
    )
    text = "\n".join(diff_lines)
    if len(text) > max_chars:
        return text[:max_chars] + "\n... [diff truncated]"
    return text
