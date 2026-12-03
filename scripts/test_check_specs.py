import datetime as dt
import types
from pathlib import Path

import check_specs
import pytest
from check_specs import main

BODY = "# Topic\n\n# 1. Purpose and Scope\n"


def spec(status: str = "implemented", extra: str = "", **dates: str) -> str:
    created = dates.get("created", "2026-10-01")
    updated = dates.get("updated", "2026-10-02")
    return (
        f"---\nstatus: {status}\ncreated: {created}\nupdated: {updated}\n---\n\n"
        + BODY
        + extra
    )


def run(tmp_path: Path, text: str, capsys: pytest.CaptureFixture[str]) -> str:
    (tmp_path / "specs").mkdir(exist_ok=True)
    (tmp_path / "specs" / "topic.spec.md").write_text(text)
    main(["--write-index"], tmp_path)
    capsys.readouterr()
    code = main([], tmp_path)
    out = capsys.readouterr().out
    return "" if code == 0 else out


@pytest.mark.parametrize(
    ("text", "error"),
    [
        (spec(), ""),
        (BODY, "missing YAML frontmatter"),
        (spec("done"), "status 'done' not one of"),
        (spec(created="2026-13-01"), "created must be YYYY-MM-DD"),
        (spec(updated="2999-01-01"), "is in the future"),
        (spec(created="2026-10-05"), "is before created"),
        (spec().replace("updated: 2026-10-02\n", ""), "frontmatter missing 'updated'"),
        (spec("partial"), "needs an 'Open items' section"),
        (spec("partial", "\n## Open items\n\n- 3.2\n"), ""),
        (spec("superseded"), "must link its replacement"),
        (spec("superseded", "\nSuperseded by [gone](gone.spec.md).\n"), "must link"),
        (spec("superseded", "\nSuperseded by [new](topic.spec.md).\n"), ""),
        (spec("superseded", "\nSuperseded by [a](a.md), [b](topic.spec.md).\n"), ""),
    ],
)
def test_spec_rules(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str, error: str
) -> None:
    out = run(tmp_path, text, capsys)
    assert (error in out) if error else out == ""


def test_index_must_list_every_spec_with_its_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    specs = tmp_path / "specs"
    specs.mkdir()
    (specs / "topic.spec.md").write_text(spec())
    assert main([], tmp_path) == 1
    assert "specs/README.md: index missing" in capsys.readouterr().out
    assert main(["--write-index"], tmp_path) == 0
    assert main([], tmp_path) == 0
    (specs / "topic.spec.md").write_text(spec("draft"))
    (specs / "other.spec.md").write_text(spec())
    assert main([], tmp_path) == 1
    out = capsys.readouterr().out
    assert "listed as 'implemented', frontmatter says 'draft'" in out
    assert "other.spec.md not listed in the index" in out
    (specs / "other.spec.md").unlink()
    (specs / "topic.spec.md").unlink()
    assert main([], tmp_path) == 1
    assert "lists topic.spec.md, which does not exist" in capsys.readouterr().out


def test_drafts_are_checked_and_indexed_on_their_own(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    specs, drafts = tmp_path / "specs", tmp_path / "drafts"
    specs.mkdir()
    drafts.mkdir()
    (specs / "topic.spec.md").write_text(spec())
    (drafts / "2026-10-01.idea.draft.md").write_text(
        spec("superseded", "\nSuperseded by [topic](../specs/topic.spec.md).\n")
    )
    assert main(["--write-index"], tmp_path) == 0
    index = (drafts / "README.md").read_text()
    assert "2026-10-01.idea.draft.md" in index
    assert "topic.spec.md" not in index
    (drafts / "2026-10-02.other.draft.md").write_text(spec("partial"))
    assert main([], tmp_path) == 1
    out = capsys.readouterr().out
    assert "drafts/2026-10-02.other.draft.md: partial doc needs" in out
    assert "drafts/README.md: 2026-10-02.other.draft.md not listed" in out


def test_repository_specs_pass() -> None:
    assert main([]) == 0


@pytest.mark.parametrize(
    ("updated", "error"), [("2026-12-03", ""), ("2026-12-04", "is in the future")]
)
def test_future_check_uses_the_utc_date(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    updated: str,
    error: str,
) -> None:
    # 2026-12-03 03:00 UTC is still 2026-12-02 22:00 in New York.
    instant = dt.datetime(2026, 12, 3, 3, tzinfo=dt.UTC)
    local = instant.astimezone(dt.timezone(dt.timedelta(hours=-5)))

    class Date(dt.date):
        @classmethod
        def today(cls) -> "Date":
            return cls(*local.timetuple()[:3])

    class DateTime(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> "DateTime":
            return cls.fromtimestamp(instant.timestamp(), tz or local.tzinfo)

    clock = types.SimpleNamespace(date=Date, datetime=DateTime, UTC=dt.UTC)
    monkeypatch.setattr(check_specs, "dt", clock)
    out = run(tmp_path, spec(created="2026-10-01", updated=updated), capsys)
    assert (error in out) if error else out == ""
