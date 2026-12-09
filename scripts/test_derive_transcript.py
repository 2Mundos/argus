"""The native worker's parsers replay every committed engine transcript."""

import json
from pathlib import Path

import pytest
import record_transcript
from derive_transcript import NATIVE_ENGINES, derive_case

CASES = sorted(
    p.parent
    for p in record_transcript.ROOT.glob("*/*/expected.json")
    if p.parent.parent.name in NATIVE_ENGINES
)


@pytest.mark.parametrize("case", CASES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_native_parsers_derive_the_committed_expected_json(case: Path) -> None:
    def read(name: str) -> str:
        return (case / name).read_text() if (case / name).exists() else ""

    expected = json.loads(read("expected.json"))
    # The server's generic-failure classifier has no native port: NanoClaw-only.
    expected["sessionTail"].pop("failure")
    assert (
        derive_case(case.parent.name, read("events.jsonl"), read("stderr.txt"))
        == expected
    )


def test_every_native_engine_has_a_committed_case() -> None:
    assert {c.parent.name for c in CASES} >= {"claude", "codex", "cursor"}


def test_record_transcript_drafts_without_bun_and_refuses_copilot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = record_transcript.ROOT / "claude" / "failure-auth"
    out = tmp_path / "events.jsonl"
    out.write_text((case / "events.jsonl").read_text())
    monkeypatch.setattr(record_transcript.shutil, "which", lambda _: None)
    draft = json.loads(record_transcript.derive_native("claude", out))
    assert draft["authExpiredFailure"] == {"provider": "claude", "kind": "auth_expired"}
    with pytest.raises(SystemExit):
        record_transcript.main(
            ["t", "1", "copilot", "c", "--source", "copilot 1.0.105", "--db", "x"]
        )
