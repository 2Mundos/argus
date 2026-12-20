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
    # Older NanoClaw-derived cases include `sessionTail.failure`; native-derived cases omit it.
    expected["sessionTail"].pop("failure", None)
    assert (
        derive_case(case.parent.name, read("events.jsonl"), read("stderr.txt"))
        == expected
    )


def test_every_native_engine_has_a_committed_case() -> None:
    assert {c.parent.name for c in CASES} >= {"claude", "codex", "cursor", "agy"}


def test_record_transcript_drafts_without_bun_and_refuses_copilot(
    tmp_path: Path,
) -> None:
    case = record_transcript.ROOT / "claude" / "failure-auth"
    out = tmp_path / "events.jsonl"
    out.write_text((case / "events.jsonl").read_text())
    draft = json.loads(record_transcript.derive("claude", out))
    assert draft["authExpiredFailure"] == {"provider": "claude", "kind": "auth_expired"}
    with pytest.raises(SystemExit):
        record_transcript.main(
            ["t", "1", "copilot", "c", "--source", "copilot 1.0.105", "--db", "x"]
        )
