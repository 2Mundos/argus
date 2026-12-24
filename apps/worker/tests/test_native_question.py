"""A native worker's question (docs/specs/worker-questions.spec.md): the envelope, the
prompt rules, redaction and the limit per attempt."""

import json
from typing import Any

import pytest
from argus_core.quota import QuotaHit
from argus_core.tasks import ClaimedTask
from argus_worker.sessions.base import Receipt
from argus_worker.sessions.engine import (
    MAX_QUESTIONS,
    Outcome,
    build_prompt,
    parse_question,
)
from test_native_checklist_completion import _done, _drive, _lease, _payload, _task
from worker_support import task_json

ASKED = {"text": "Keep the old endpoint?", "options": ["keep it", "remove it"]}


def _ask(**question: Any) -> str:
    return "Context.\n" + json.dumps({"question": question or ASKED})


@pytest.mark.parametrize(
    ("reply", "asked"),
    [
        (_ask(), True),
        ("```json\n" + json.dumps({"question": ASKED}, indent=1) + "\n```", True),
        (json.dumps(json.loads(_payload(_done("a"))) | {"question": ASKED}), True),
        (_payload(_done("a")) + _ask(), True),
        (_ask() + _payload(_done("a")), False),  # the last envelope decides
        ("ASK: keep it?", False),
        ("Should I keep the old endpoint?", False),
        ('The API sent {"body": {"question": {"text": "x"}}}', False),
        ('{"summary": "x", "data": {}, "question": null}', False),
    ],
)
def test_only_the_last_envelope_can_be_a_question(reply: str, asked: bool) -> None:
    found = parse_question(reply, 1)
    assert (found is not None) is asked
    if found is not None:
        assert not isinstance(found, str)
        assert (found.question, found.options) == (ASKED["text"], ASKED["options"])


async def test_a_question_is_sent_redacted_and_the_answer_resumes_the_session() -> None:
    secret = "ghp_" + "a1B2" * 8
    reply = _ask(
        text=f"Is {secret} the right key?",
        options=["yes", f"no, not {secret}"],
        category="assistance",
        resource="postgres",
    )
    done = _payload(_done("a"))
    engine, session, d = await _drive(_task(enabled=False), [reply, done])
    assert d is not None and d.kind == "ask"
    assert (d.category, d.resource, len(d.options)) == ("assistance", "postgres", 2)
    assert secret not in d.text + "".join(d.options)
    assert "[redacted]" in d.text

    await session.inject("the answer")
    d = await session.next_directive()
    assert d is not None and d.kind == "complete"
    assert engine.prompts[1:] == ["the answer"]


async def test_an_engine_without_sessions_gets_the_task_with_the_answer() -> None:
    task = _task(enabled=False)
    engine, session, d = await _drive(task, [_ask(), "done"])
    assert d is not None and d.kind == "ask"
    engine.resumable = False
    await session.inject("keep it")
    await session.next_directive()
    for part in (task.title, "Keep the old endpoint?", "keep it"):
        assert part in engine.prompts[1]


@pytest.mark.parametrize(
    "bad", [{"options": ["a", "b"]}, {"text": "  "}, {"text": "x", "options": ["one"]}]
)
async def test_an_unusable_question_is_guided_once_and_then_ignored(bad: dict) -> None:
    broken = json.dumps({"question": bad})
    engine, _, d = await _drive(_task(enabled=False), [broken, _ask()])
    assert d is not None and d.kind == "ask"
    assert "question was not sent" in engine.prompts[1]

    engine, _, d = await _drive(_task(enabled=False), [broken, broken])
    assert d is not None and d.kind == "complete"
    assert len(engine.prompts) == 2


@pytest.mark.parametrize("gives_in", [True, False])
async def test_questions_are_limited_per_attempt(gives_in: bool) -> None:
    last = _payload(_done("a")) if gives_in else _ask()
    replies: list[str | None] = [_ask()] * (MAX_QUESTIONS + 1)
    engine, session, d = await _drive(_task(enabled=False), [*replies, last])
    for _ in range(MAX_QUESTIONS):
        assert d is not None and d.kind == "ask"
        await session.inject("an answer")
        d = await session.next_directive()
    assert "decide on your own" in engine.prompts[-1]
    assert d is not None
    assert (d.kind, d.reason) == (
        ("complete", None) if gives_in else ("fail", "worker_fail")
    )


async def test_a_waiting_steer_goes_before_the_question() -> None:
    task = _task(enabled=False)
    engine, session, d = await _drive(task, [_ask(), _ask(), "done"])
    assert d is not None and d.kind == "ask"
    # Two messages: the first starts a turn, the second waits for it to end.
    read: list[str] = []
    first, second, cancelled = (
        Receipt(lambda name=name: read.append(name))
        for name in ("first", "second", "cancelled")
    )
    await session.inject("first", first)
    await session.inject("remove it", second)
    await session.inject("a typo", cancelled)
    assert read == ["first"]
    cancelled.cancelled = True
    d = await session.next_directive()
    assert d is not None and d.kind == "complete"
    assert engine.prompts[1:] == ["first", "remove it"]
    assert read == ["first", "second"]


@pytest.mark.parametrize("resumable", [True, False])
async def test_a_steer_whose_turn_hit_the_quota_reaches_a_fresh_session(
    resumable: bool,
) -> None:
    hit = QuotaHit(until=None, reason="limit reached", code="quota_exhausted")
    engine, session, _ = await _drive(
        _task(enabled=False),
        [_ask(), Outcome("quota", quota=hit), "done"],
        resumable=resumable,
    )
    await session.inject("use the new port", Receipt(lambda: None))
    d = await session.next_directive()
    assert d is not None and d.kind == "quota"
    await session.apply_lease(_lease())
    await session.next_directive()
    # A resumed session already holds the message; a fresh one never saw it.
    assert ("use the new port" in engine.prompts[2]) is not resumable


def test_the_prompt_offers_questions_except_to_a_review() -> None:
    def prompt(**over: Any) -> str:
        pin = {"executor": "agent", "model": "m-1"}
        return build_prompt(
            ClaimedTask.model_validate(task_json(executor_model=pin, **over)), "claude"
        )

    assert '{"question": {"text"' in prompt()
    assert "ask for assistance and name the executor" in prompt()
    review = prompt(kind="code_review")
    assert '"question"' not in review
    assert "end by saying what blocked it" in review
