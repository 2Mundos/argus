#!/usr/bin/env python3
"""Copy one attempt's raw engine events into a transcript case directory.

    ARGUS_DB=copy-of-argus.db scripts/record_transcript.py <task_id> <attempt> \
        <engine> <case> --source "<task or incident, engine CLI and version>" \
        [--redact VALUE ...] [--stderr PATH] [--root DIR] [--derive worker|nanoclaw]

Reads the attempt's delegate log (the engine's output, one event or line per row)
and writes <root>/<engine>/<case>/ with:
  events.jsonl   redacted (credentials, emails, home paths, each --redact value, such
                 as a repository name), long strings cut to a cap, structure kept;
                 the case stays under 200 KB
  stdout.txt     instead of events.jsonl for a text engine (copilot prints plain text):
                 the same lines, redacted and cut the same way, never parsed as JSON
  stderr.txt     only with --stderr PATH (the engine's stderr, such as a delegate .err
                 file) and only when it is not empty: its last 16 KiB, redacted the
                 same way; a stale one is removed
  source.md      the --source line; it must name the engine version
  expected.json  a DRAFT of what the current code derives (needs `bun`, see
                 integrations/nanoclaw/transcripts-derive.ts); review it before committing
Review the redaction by reading events.jsonl. See
docs/drafts/2026-11-04.engine-transcript-replay.draft.md.

Point it at a copy of the database: it opens the file read-only, never the live one.
"""

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from argus_core.redact import redact as redact_credentials
from derive_transcript import NATIVE_ENGINES, derive_case

REPO = Path(__file__).resolve().parents[1]
ROOT = REPO / "packages/worker-tools/fixtures/transcripts"
NANOCLAW = REPO / "integrations/nanoclaw"
TOOLS = REPO / "packages/worker-tools"
DERIVE = NANOCLAW / "transcripts-derive.ts"
MAX_BYTES = 200 * 1024
STRING_CAPS = (2000, 500, 120)
STDERR_MAX_BYTES = 16 * 1024  # the server's stderr-tail artifact bound
# Engines whose output is plain text, as in integrations/nanoclaw/transcripts-derive.ts.
TEXT_ENGINES = frozenset({"copilot"})
_VERSION = re.compile(r"\d+\.\d+")


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_HOME = re.compile(r"(/home|/Users)/[^/\s\"']+")


def scrub(text: str, extra: tuple[str, ...] = ()) -> str:
    """`text` with credentials, emails, home paths and the `extra` values masked."""
    for value in extra:
        text = text.replace(value, "[redacted]")
    text = redact_credentials(text)
    text = _EMAIL.sub("[redacted email]", text)
    return _HOME.sub(r"\1/user", text)


def _cut(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    return f"{text[:cap]}… [{len(text) - cap} chars trimmed]"


def trim(value: Any, cap: int) -> Any:
    """`value` with every string longer than `cap` cut; keys, nesting and order stay."""
    if isinstance(value, str):
        return _cut(value, cap)
    if isinstance(value, list):
        return [trim(v, cap) for v in value]
    if isinstance(value, dict):
        return {k: trim(v, cap) for k, v in value.items()}
    return value


def tail_text(data: bytes, limit: int = STDERR_MAX_BYTES) -> str:
    """The last `limit` bytes of `data` as text; a cut character is dropped, not split."""
    if len(data) > limit:
        data = data[-limit:]
        while data and data[0] & 0xC0 == 0x80:  # UTF-8 continuation byte
            data = data[1:]
    return data.decode("utf-8", errors="replace")


def stderr_text(path: Path, extra: tuple[str, ...] = ()) -> str:
    """stderr.txt text: the scrubbed last 16 KiB of the file, capped again after scrubbing."""
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - STDERR_MAX_BYTES))
        raw = f.read()
    text = tail_text(raw)
    return tail_text(scrub(text, extra).encode())


def render(
    lines: list[str], extra: tuple[str, ...] = (), reserve: int = 0, text: bool = False
) -> str:
    """events.jsonl (or, with `text`, stdout.txt) text for the scrubbed log lines, trimmed
    with the largest cap that fits in MAX_BYTES less the `reserve` kept for the other files."""
    lines = [scrub(line, extra) for line in lines]
    for cap in STRING_CAPS:
        rows = []
        for line in lines:
            try:
                if text:
                    raise ValueError("text engine")
                rows.append(json.dumps(trim(json.loads(line), cap), ensure_ascii=False))
            except ValueError:  # not JSON (stderr or plain text): keep it as a line
                rows.append(_cut(line, cap).replace("\n", " "))
        text = "\n".join(rows) + "\n"
        if len(text.encode()) <= MAX_BYTES - reserve:
            return text
    raise SystemExit(
        f"events stay above {MAX_BYTES - reserve} bytes with a {STRING_CAPS[-1]} cap"
    )


def record(db: sqlite3.Connection, task_id: str, attempt: int) -> list[str]:
    lines = [
        r[0]
        for r in db.execute(
            "SELECT line FROM task_log WHERE task_id = ? AND attempt = ?"
            " AND source = 'delegate' ORDER BY seq",
            (task_id, attempt),
        )
    ]
    if not lines:
        raise SystemExit(f"attempt {attempt} of {task_id} has no delegate log lines")
    return lines


def derive(engine: str, output: Path, stderr: Path | None = None) -> str:
    """expected.json text: what the channel's parsers and the server's session-tail
    classification derive from the recording (its output and, if any, stderr.txt)."""
    # The deriver imports ./engines/* as installed; stage that layout from both trees.
    skip = shutil.ignore_patterns("fixtures", "tests", "node_modules", "__pycache__")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(NANOCLAW, tmp, ignore=skip, dirs_exist_ok=True)
            shutil.copytree(TOOLS, tmp, ignore=skip, dirs_exist_ok=True)
            out = subprocess.run(
                [
                    "bun",
                    str(Path(tmp) / DERIVE.name),
                    engine,
                    str(output),
                    *([str(stderr)] if stderr else []),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
    except FileNotFoundError:
        raise SystemExit("bun is not installed; it derives expected.json") from None
    except subprocess.CalledProcessError as e:
        raise SystemExit(f"deriving expected.json failed: {e.stderr.strip()}") from None
    return out.stdout


def derive_native(engine: str, output: Path, stderr: Path | None = None) -> str:
    """expected.json text from the native worker's parsers (no NanoClaw, no bun)."""
    derived = derive_case(
        engine, output.read_text(), stderr.read_text() if stderr else ""
    )
    return json.dumps(derived, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("task_id")
    parser.add_argument("attempt", type=int)
    parser.add_argument("engine")
    parser.add_argument("case")
    parser.add_argument(
        "--source",
        required=True,
        help="one line: task or incident, engine CLI and version",
    )
    parser.add_argument(
        "--redact",
        action="append",
        default=[],
        metavar="VALUE",
        help="extra text to mask, such as a repository name",
    )
    parser.add_argument(
        "--stderr",
        type=Path,
        metavar="PATH",
        help="file with the engine's stderr; its last 16 KiB is kept, redacted",
    )
    parser.add_argument(
        "--derive",
        choices=("worker", "nanoclaw"),
        default="worker",
        help="who drafts expected.json: the native worker's parsers (default; no "
        "sessionTail.failure, no copilot) or NanoClaw's transcripts-derive.ts (bun)",
    )
    parser.add_argument("--db", default=os.environ.get("ARGUS_DB"), help="or $ARGUS_DB")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    if not args.db:
        parser.error("give the database copy with --db or ARGUS_DB")
    for part in (args.engine, args.case):
        if not part or part in (".", "..") or "/" in part or "\\" in part:
            parser.error(f"not a plain directory name: {part!r}")
    if args.derive == "worker" and args.engine not in NATIVE_ENGINES:
        parser.error(
            f"no native parser for {args.engine}; use --derive nanoclaw "
            f"(native: {', '.join(NATIVE_ENGINES)})"
        )
    if not _VERSION.search(args.source):
        parser.error("--source must name the engine version, such as 'copilot 1.0.105'")
    extra = tuple(args.redact)
    text_engine = args.engine in TEXT_ENGINES
    output_name, stale_name = (
        ("stdout.txt", "events.jsonl")
        if text_engine
        else ("events.jsonl", "stdout.txt")
    )
    stderr = ""
    if args.stderr:
        try:
            stderr = stderr_text(args.stderr, extra)
        except OSError as e:
            parser.error(f"cannot read --stderr: {e}")
        if not stderr.strip():
            stderr = ""
    db_path = Path(args.db).resolve()
    if not db_path.is_file():
        parser.error(f"database not found: {db_path}")
    # as_uri() percent-encodes ? # and % in the name; a raw path would end at the first ?
    db = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    try:
        text = render(
            record(db, args.task_id, args.attempt),
            extra,
            len(stderr.encode()),
            text=text_engine,
        )
    finally:
        db.close()
    source = scrub(args.source, extra).strip() + "\n"
    with tempfile.TemporaryDirectory() as tmp:  # derive reads files; write nothing yet
        output = Path(tmp) / output_name
        output.write_text(text)
        stderr_file = None
        if stderr:
            stderr_file = Path(tmp) / "stderr.txt"
            stderr_file.write_text(stderr)
        draft = derive if args.derive == "nanoclaw" else derive_native
        expected = draft(args.engine, output, stderr_file)
    sizes = [len(t.encode()) for t in (text, stderr, expected, source)]
    if sum(sizes) > MAX_BYTES:
        raise SystemExit(
            f"case is {sum(sizes)} bytes ({output_name} {sizes[0]}, stderr {sizes[1]},"
            f" expected {sizes[2]}, source {sizes[3]}); the limit is {MAX_BYTES}"
        )
    case = args.root / args.engine / args.case
    case.mkdir(parents=True, exist_ok=True)
    (case / output_name).write_text(text)
    (case / stale_name).unlink(missing_ok=True)
    (case / "source.md").write_text(source)
    (case / "expected.json").write_text(expected)
    if stderr:
        (case / "stderr.txt").write_text(stderr)
    else:
        (case / "stderr.txt").unlink(missing_ok=True)
    print(case)
    return 0


if __name__ == "__main__":
    sys.exit(main())
