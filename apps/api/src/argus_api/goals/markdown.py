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
from collections.abc import Iterator
from dataclasses import dataclass, field

from argus_core.goals import (
    MAX_EXCLUDED_ITEMS,
    MAX_GOAL_CRITERIA,
    CriterionInput,
    ExclusionKind,
    GoalExcludedItem,
    ProjectSpecStatus,
)

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_BULLET_RE = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
_CHECK_RE = re.compile(r"^\[([ xX])\]\s+(.+)$")
# A short paragraph that titles the list under it: `Non-goals:` or `**Non-goals**`.
_LABEL_RE = re.compile(r"^(?=.{1,60}$)(?:.+:\**|\*\*[^*]+\*\*)\s*$")
_SECTION_NUM_RE = re.compile(r"^§?\s*(\d+(?:\.\d+)*)\b")
_MAX_PROPOSED = MAX_GOAL_CRITERIA
_MIN_OUTCOME_CHARS = 12
_EVIDENCE = "Verified test, artifact, or review proving this requirement"
_DONE_EVIDENCE = (
    "The spec marks this item done; cite the file, test or review that proves it"
)

# Section titles whose items describe context, not deliverables (goals spec 3.1.1).
# A whole title must match, after its number and one leading qualifier are removed.
_CONTEXT_TITLES: dict[str, ExclusionKind] = {
    title: kind
    for kind, titles in {
        ExclusionKind.NON_GOAL: (
            "non goals",
            "non goal",
            "nongoals",
            "out of scope",
            "not in scope",
            "exclusions",
        ),
        ExclusionKind.GLOSSARY: (
            "glossary",
            "terms",
            "terminology",
            "definitions",
            "vocabulary",
        ),
        ExclusionKind.OPEN_QUESTION: (
            "open questions",
            "open question",
            "questions",
            "open issues",
            "open decisions",
            "unresolved questions",
            "tbd",
        ),
        ExclusionKind.CONSTRAINT: (
            "constraints",
            "constraint",
            "assumptions",
            "limitations",
        ),
        ExclusionKind.CURRENT_STATE: (
            "current state",
            "current situation",
            "current behavior",
            "current behaviour",
            "current status",
            "existing state",
            "verification boundary",
            "status quo",
            "as is",
            "today",
            "background",
            "context",
            "problem",
            "problem statement",
            "motivation",
        ),
        ExclusionKind.RATIONALE: (
            "rationale",
            "design rationale",
            "decision rationale",
            "why",
            "alternatives",
            "alternatives considered",
            "considered alternatives",
            "rejected alternatives",
            "trade offs",
            "tradeoffs",
        ),
        ExclusionKind.HISTORY: (
            "history",
            "changelog",
            "change log",
            "revision history",
            "references",
            "related documents",
            "related specs",
            "related work",
            "see also",
        ),
    }.items()
    for title in titles
}
_QUALIFIER_RE = re.compile(
    r"^(?:key|known|main|project|technical|general|remaining|explicit|important)\s+"
)
_SCOPED_RE = re.compile(r"\s+(?:of|for|in|as of|on)\s+.+$")
# "Terms of service" or "History of a task" may be a feature.
_AMBIGUOUS_WHEN_SCOPED = frozenset(
    {"terms", "context", "history", "references", "questions", "problem", "exclusions"}
)

EXCLUSION_REASONS: dict[ExclusionKind, str] = {
    ExclusionKind.NON_GOAL: "Listed as a non-goal or out of scope",
    ExclusionKind.GLOSSARY: "Defines a term",
    ExclusionKind.OPEN_QUESTION: "An open question, not a decided requirement",
    ExclusionKind.CONSTRAINT: "A constraint or assumption on the work, not an outcome",
    ExclusionKind.CURRENT_STATE: "Describes the current state or background",
    ExclusionKind.RATIONALE: "Explains a decision",
    ExclusionKind.HISTORY: "History or a reference",
    ExclusionKind.OUTSIDE_CHECKLIST: "Outside the spec's own checklist",
    ExclusionKind.PROSE_SECTION: "Text outside a list, not split into items; it may state requirements",
    ExclusionKind.OVER_LIMIT: f"Past the limit of {MAX_GOAL_CRITERIA} criteria",
    ExclusionKind.NOT_REVIEWED: "The review did not say what to do with this item",
    ExclusionKind.OTHER: "Too short to state an outcome",
}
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


def body_first_line(text: str, body: str) -> int:
    """The 1-based line of `text` where `body`, its frontmatter-free tail, starts."""
    return 1 + text.count("\n") - body.count("\n")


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
    excluded_items: list[GoalExcludedItem] = field(default_factory=list)
    omitted_items: int = 0
    error: str | None = None


@dataclass(frozen=True)
class Extraction:
    criteria: list[CriterionInput]
    excluded: list[GoalExcludedItem]
    omitted: int  # past `MAX_EXCLUDED_ITEMS`, listed nowhere


@dataclass
class _Item:
    line: int
    text: str
    heading: str | None
    kind: ExclusionKind | None = None
    checked: bool | None = None  # None: not a checklist item


@dataclass
class _Section:
    line: int
    title: str
    kind: ExclusionKind | None
    is_root: bool
    prose: list[str] = field(default_factory=list)


def _unfenced(lines: list[str]) -> Iterator[tuple[int, str]]:
    """The 1-based lines outside fenced code blocks."""
    fence = ""
    for idx, line in enumerate(lines, start=1):
        if m := _FENCE_RE.match(line):
            marker = m.group(1)
            if not fence:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = ""
        elif not fence:
            yield idx, line


def parse_headings(markdown: str) -> list[MarkdownHeading]:
    """Parse ATX headings outside fenced code blocks with 1-based line ranges."""
    lines = markdown.splitlines()
    raw: list[tuple[int, str, int]] = []
    for idx, line in _unfenced(lines):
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


def slice_spec(
    markdown: str, section: str | None = None, *, first_line: int = 1
) -> SpecSlice:
    """Slice a Markdown document to `section` (or the whole document), list
    excluded sections, and sort its items deterministically. `first_line` is where
    `markdown` starts in its file, so references name the file's own lines."""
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
        section_label = default_ref = chosen.title
        base_line = start
    else:
        excerpt = markdown.strip()
        excluded_top = []
        section_label = None  # the whole document
        default_ref = headings[0].title if headings else None
        base_line = 1 + next((i for i, ln in enumerate(lines) if ln.strip()), 0)

    found = extract_criteria(
        excerpt, base_line=base_line + first_line - 1, default_ref=default_ref
    )
    return SpecSlice(
        excerpt=excerpt,
        section_label=section_label,
        excluded_sections=excluded_top[:50],
        proposed_criteria=found.criteria,
        excluded_items=found.excluded,
        omitted_items=found.omitted,
    )


def extract_criteria(
    excerpt: str, *, base_line: int = 1, default_ref: str | None = None
) -> Extraction:
    """Sort a spec's items into candidate criteria and context, with no model call.

    Items in sections such as Non-Goals or Glossary are context. Candidates are the
    checklist items, else the bullets, else the subheadings. Everything else is
    excluded with a reason, never dropped, so a reviewer can restore it."""
    items, sections = _scan(excerpt, base_line, default_ref)
    candidates: list[_Item] = []
    excluded: list[GoalExcludedItem] = []
    has_checklist = any(i.kind is None and i.checked is not None for i in items)
    for item in items:
        if item.kind is None and has_checklist and item.checked is None:
            item.kind = ExclusionKind.OUTSIDE_CHECKLIST
        elif item.kind is None and len(item.text) < _MIN_OUTCOME_CHARS:
            item.kind = ExclusionKind.OTHER
        if item.kind is None:
            candidates.append(item)
        else:
            excluded.append(_excluded(item, item.kind))

    from_sections = not candidates
    if from_sections:
        # A spec written as prose: each requirement section is one outcome.
        candidates = [
            _Item(s.line, f"Satisfy section: {s.title}", s.title)
            for s in sections
            if s.kind is None and not s.is_root
        ]
    from_text = not candidates and not items and len(sections) < 2
    if from_text and excerpt.strip():
        first_line = next(
            (ln.strip().lstrip("# ").strip() for ln in excerpt.splitlines()), ""
        )
        candidates = [
            _Item(base_line, first_line or "Deliver the specified outcome", default_ref)
        ]
    # Text outside lists is not split into items, but may state requirements: show it
    # unless its section is itself a candidate.
    for s in sections:
        covered = from_text if s.is_root else from_sections and s.kind is None
        if s.prose and not covered:
            excluded.append(
                _excluded(
                    _Item(s.line, " ".join(s.prose), s.title),
                    s.kind or ExclusionKind.PROSE_SECTION,
                )
            )

    over = [_excluded(i, ExclusionKind.OVER_LIMIT) for i in candidates[_MAX_PROPOSED:]]
    excluded = over + excluded
    return Extraction(
        criteria=[
            CriterionInput(
                id=f"c{idx}",
                outcome=_cut(item.text),
                evidence_requirement=_DONE_EVIDENCE if item.checked else _EVIDENCE,
                source_ref=_fmt_ref(item.heading, item.line),
            )
            for idx, item in enumerate(candidates[:_MAX_PROPOSED], 1)
        ],
        excluded=excluded[:MAX_EXCLUDED_ITEMS],
        omitted=max(0, len(excluded) - MAX_EXCLUDED_ITEMS),
    )


def _scan(
    excerpt: str, base_line: int, default_ref: str | None
) -> tuple[list[_Item], list[_Section]]:
    """List items and sections in document order, each with its context kind."""
    headings = parse_headings(excerpt)
    lines = excerpt.splitlines()
    by_line = {h.start_line: h for h in headings}
    items: list[_Item] = []
    sections: list[_Section] = []
    stack: list[tuple[int, _Section]] = []  # open sections, outermost first
    label: ExclusionKind | None = None  # a "Non-goals:" paragraph heading its list
    parents: list[tuple[int, ExclusionKind | None]] = []  # open bullets by indent
    current: _Item | None = None  # the item a wrapped line continues
    after_blank = True
    visible = {number for number, _ in _unfenced(lines)}

    def note(number: int, line: str) -> None:
        """Keep text that belongs to no item with its section."""
        if not stack:  # text before the first heading
            root = _Section(
                line=base_line + number - 1,
                title=default_ref or "Introduction",
                kind=None,
                is_root=True,
            )
            sections.append(root)
            stack.append((0, root))
        stack[-1][1].prose.append(_clean_text(line))

    for number, line in enumerate(lines, start=1):
        if number not in visible:
            if line.strip() and not _FENCE_RE.match(line):
                note(number, line)
            continue
        if heading := by_line.get(number):
            while stack and stack[-1][0] >= heading.level:
                stack.pop()
            # The document title, or the section the operator chose, holds everything:
            # its name says nothing about each item.
            is_root = heading is headings[0] and heading.end_line == len(lines)
            inherited = stack[-1][1].kind if stack else None
            section = _Section(
                line=base_line + number - 1,
                title=heading.title,
                kind=None if is_root else context_kind(heading.title) or inherited,
                is_root=is_root,
            )
            sections.append(section)
            stack.append((heading.level, section))
            label, parents, current, after_blank = None, [], None, True
            continue
        if not line.strip():
            current, after_blank = None, True
            continue
        section = stack[-1][1] if stack else None
        if m := _BULLET_RE.match(line):
            indent = len(m.group(1).expandtabs(4))
            text = _clean_text(m.group(2))
            check = _CHECK_RE.match(text)
            if check:
                text = check.group(2)
            while parents and parents[-1][0] >= indent:
                parents.pop()
            kind = (
                (section.kind if section else None)
                or label
                or (parents[-1][1] if parents else None)
                or _inline_kind(text)
            )
            parents.append((indent, kind))
            current = _Item(
                line=base_line + number - 1,
                text=text,
                heading=section.title if section else default_ref,
                kind=kind,
                checked=check.group(1) in "xX" if check else None,
            )
            items.append(current)
        elif current is not None:
            current.text = f"{current.text} {_clean_text(line)}"
        else:
            is_label = bool(_LABEL_RE.match(line))
            if after_blank and not line[0].isspace():
                label = context_kind(line) if is_label else None
                parents = []
            # A line that only names or introduces its list says nothing by itself.
            if not (is_label and (label or line.rstrip(" *").endswith(":"))):
                note(number, line)
        after_blank = False
    for item in items:
        if item.kind is None and item.text.endswith("?"):
            item.kind = ExclusionKind.OPEN_QUESTION
    return items, sections


def context_kind(title: str) -> ExclusionKind | None:
    """The context a heading or label names, or None when its items may be
    requirements. The whole title must be context: "Constraints" is, "Constraint
    solver" and "Non-goals and rollout" are not."""
    text = re.sub(r"[*_`]", "", title).strip().rstrip(":").strip().lower()
    text = re.sub(r"^§?\s*\d+(?:\.\d+)*[.)]?\s+", "", text)
    text = re.sub(r"\s*\([^)]*\)$", "", text)
    text = re.sub(r"[-\u2010-\u2015\s]+", " ", text).strip()
    if kind := _context_part(text):
        return kind
    parts = [p for p in re.split(r"\s*(?:[,/&+]|\b(?:and|or)\b)\s*", text) if p]
    kinds = [_context_part(p) for p in parts]
    return kinds[0] if kinds and all(kinds) else None


def _context_part(text: str) -> ExclusionKind | None:
    if text.startswith("why "):
        return ExclusionKind.RATIONALE
    for candidate in (text, _QUALIFIER_RE.sub("", text)):
        if kind := _CONTEXT_TITLES.get(candidate):
            return kind
        base = _SCOPED_RE.sub("", candidate)
        if base != candidate and base not in _AMBIGUOUS_WHEN_SCOPED:
            return _CONTEXT_TITLES.get(base)
    return None


def _inline_kind(text: str) -> ExclusionKind | None:
    """`Non-goal: no billing` names its own context; a bare `Constraints:` also
    covers the bullets nested under it."""
    head, colon, _ = text.partition(":")
    return context_kind(head) if colon and len(head) <= 40 else None


def _excluded(item: _Item, kind: ExclusionKind) -> GoalExcludedItem:
    return GoalExcludedItem(
        text=_cut(item.text) or "(empty item)",
        source_ref=_fmt_ref(item.heading, item.line),
        kind=kind,
        reason=EXCLUSION_REASONS[kind],
    )


def _cut(text: str, limit: int = 500) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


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
