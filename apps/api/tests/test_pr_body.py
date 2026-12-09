"""Closing-keyword matcher shared with argus-task (settings spec 3.17)."""

import json
from pathlib import Path

from argus_api.tasks.pr_body import closing_reference

CASES = json.loads(
    (
        Path(__file__).parents[3]
        / "packages/worker-tools/fixtures/pr-body-refs/cases.json"
    ).read_text()
)


def test_matches_the_shared_fixture() -> None:
    for case in CASES["positive"]:
        found = closing_reference(case["body"])
        assert found is not None, case["body"]
        assert (found.keyword, found.ref) == (case["keyword"], case["ref"])
    for body in CASES["negative"]:
        assert closing_reference(body) is None, body
