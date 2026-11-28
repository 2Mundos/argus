"""The acceptance receipt's verdict: a skipped core test blocks, never passes."""

from pathlib import Path

import pytest
from integrations_acceptance import CODEX_TEST, EXIT_USAGE, main, results, verdict


def case(name: str, outcome: str) -> dict:
    return {"test": f"m::{name}", "outcome": outcome}


@pytest.mark.parametrize(
    ("tests", "codex", "expected"),
    [
        ([case("a", "passed"), case(CODEX_TEST, "skipped")], False, ("passed", [])),
        (
            [case("a", "passed"), case(CODEX_TEST, "skipped")],
            True,
            ("blocked", [f"m::{CODEX_TEST}"]),
        ),
        ([case("a", "skipped")], False, ("blocked", ["m::a"])),
        ([case("a", "failed"), case("b", "skipped")], False, ("failed", ["m::a"])),
        ([], False, ("failed", ["no test ran"])),
    ],
)
def test_verdict(tests: list[dict], codex: bool, expected: tuple) -> None:
    assert verdict(tests, codex) == expected


def test_results_reads_outcomes_and_skip_reasons(tmp_path: Path) -> None:
    junit = tmp_path / "j.xml"
    junit.write_text(
        '<testsuites><testsuite><testcase classname="m" name="a"/>'
        '<testcase classname="m" name="b"><skipped message="needs curl"/></testcase>'
        '<testcase classname="m" name="c"><failure message="boom"/></testcase>'
        "</testsuite></testsuites>"
    )
    assert results(junit) == [
        {"test": "m::a", "outcome": "passed"},
        {"test": "m::b", "outcome": "skipped", "detail": "needs curl"},
        {"test": "m::c", "outcome": "failed", "detail": "boom"},
    ]


def test_refuses_a_checkout_without_a_build_or_the_live_app(tmp_path: Path) -> None:
    assert main(["--nanoclaw", str(tmp_path)]) == EXIT_USAGE
    assert main(["--codex-runner", "/app"]) == EXIT_USAGE


def test_failure_text_never_carries_a_grant_or_proxy_credential(tmp_path: Path) -> None:
    junit = tmp_path / "j.xml"
    junit.write_text(
        '<testsuites><testsuite><testcase classname="m" name="a">'
        "<failure message=\"b'CONNECT http://10.0.0.5:9/mcp/AbC-12_x via http://x:tok@127.0.0.1:1"
        "\\r\\nProxy-Authorization: Basic eDp0b2s=\\r\\n'\"/>"
        "</testcase></testsuite></testsuites>"
    )
    [case] = results(junit)
    assert case["detail"] == (
        "b'CONNECT http://10.0.0.5:9/mcp/<redacted> via http://<redacted>@127.0.0.1:1"
        "\\r\\nProxy-Authorization: <redacted>\\r\\n'"
    )
