"""The fenced, bounded JSON-lines reader."""

import os
from pathlib import Path

from argus_worker.relays.fenced import FencedReader


async def test_returns_complete_lines_once_and_holds_a_partial_line(
    tmp_path: Path,
) -> None:
    file = tmp_path / "r.jsonl"
    r = FencedReader(file)
    assert (await r.read()).lines == []  # no file yet
    file.write_text('a\nb\n{"half":')
    assert (await r.read()).lines == ["a", "b"]
    assert (await r.read()).lines == []
    with file.open("a") as f:
        f.write("1}\n")
    assert (await r.read()).lines == ['{"half":1}']


async def test_drops_an_overlong_line_including_one_arriving_in_pieces(
    tmp_path: Path,
) -> None:
    file = tmp_path / "r.jsonl"
    r = FencedReader(file, max_line=10)
    file.write_text(f"{'x' * 30}\nok\n")
    got = await r.read()
    assert (got.lines, got.oversized) == (["ok"], 1)
    with file.open("a") as f:
        f.write("y" * 25)  # runaway line, no newline yet
    got = await r.read()
    assert (got.lines, got.oversized) == ([], 1)
    with file.open("a") as f:
        f.write("y" * 25)  # still the same line: not counted twice
    got = await r.read()
    assert (got.lines, got.oversized) == ([], 0)
    with file.open("a") as f:
        f.write("\nnext\n")
    assert (await r.read()).lines == ["next"]


async def test_reads_at_most_read_max_bytes_per_call_and_reports_what_is_left(
    tmp_path: Path,
) -> None:
    file = tmp_path / "r.jsonl"
    r = FencedReader(file, read_max=8)
    file.write_text("aaa\nbbb\nccc\nddd\n")
    assert (await r.read()).lines == ["aaa", "bbb"]
    assert r.unread == 8
    assert (await r.read()).lines == ["ccc", "ddd"]
    assert r.unread == 0


async def test_starts_over_when_the_file_shrank_or_was_replaced(tmp_path: Path) -> None:
    file = tmp_path / "r.jsonl"
    r = FencedReader(file)
    file.write_text("one\ntwo\n")
    assert (await r.read()).lines == ["one", "two"]
    file.write_text("x\n")  # truncated and rewritten
    got = await r.read()
    assert (got.lines, got.restarted) == (["x"], True)
    (tmp_path / "new").write_text("y\nz\nw\n")  # rotated: a different file at the path
    os.rename(tmp_path / "new", file)
    got = await r.read()
    assert (got.lines, got.restarted) == (["y", "z", "w"], True)


async def test_refuses_a_symlink_and_stays_refused(tmp_path: Path) -> None:
    (tmp_path / "secret").write_text("leak\n")
    file = tmp_path / "r.jsonl"
    os.symlink(tmp_path / "secret", file)
    r = FencedReader(file)
    assert (await r.read()).lines == []
    assert r.refused == "symlink"
    file.unlink()
    file.write_text("late\n")
    assert (await r.read()).lines == []  # the caller stops; the reader does not recover


async def test_refuses_a_directory_and_a_hard_linked_file(tmp_path: Path) -> None:
    as_dir = tmp_path / "d.jsonl"
    as_dir.mkdir()
    a = FencedReader(as_dir)
    await a.read()
    assert a.refused == "not_a_plain_file"

    (tmp_path / "orig").write_text("x\n")
    linked = tmp_path / "l.jsonl"
    os.link(tmp_path / "orig", linked)
    b = FencedReader(linked)
    assert (await b.read()).lines == []
    assert b.refused == "not_a_plain_file"
