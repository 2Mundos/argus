"""Token and cost figures an engine printed, never estimated.

Port of `packages/worker-tools/engines/usage.mjs` `parseUsage`; the same field rule:
`input_tokens` is fresh input plus cache-creation, `cached_input_tokens` is the
cache read. No recognizable usage is `not_reported` with a reason, never zeros. `EngineSession` queues each turn as a spool-shaped record that the usage relay posts.
"""

import math
from typing import Any

from argus_worker.sessions.failures import json_objects

Usage = dict[str, Any]


def _num(x: Any) -> float | None:
    ok = (
        isinstance(x, (int, float))
        and not isinstance(x, bool)
        and math.isfinite(x)
        and x >= 0
    )
    return x if ok else None


def _first(obj: Any, *names: str) -> float | None:
    if not isinstance(obj, dict):
        return None
    return next((v for n in names if (v := _num(obj.get(n))) is not None), None)


def _not_reported(reason: str) -> Usage:
    return {"measurement": "not_reported", "reason": reason}


def _measured(
    parts: list[tuple[float, float, float, float | None, int]],
    model: Any,
    turns: int | None = None,
) -> Usage:
    cost = None
    for part in parts:
        if part[3] is not None:
            cost = (cost or 0) + part[3]
    return {
        "measurement": "measured",
        "input_tokens": round(sum(p[0] for p in parts)),
        "output_tokens": round(sum(p[1] for p in parts)),
        "cached_input_tokens": round(sum(p[2] for p in parts)),
        "cost_usd": cost,
        "model": model[:100] if isinstance(model, str) and model else None,
        "turns": turns if turns is not None else sum(p[4] for p in parts),
    }


def _claude(objs: list[dict[str, Any]]) -> Usage:
    result = next(
        (o for o in reversed(objs) if o.get("type") == "result" or "usage" in o), None
    )
    if result is None:
        return _not_reported("no_result_object")
    cost = _num(result.get("total_cost_usd"))
    raw_turns = _num(result.get("num_turns"))
    turns = int(raw_turns) if raw_turns is not None else 1
    per_model = result.get("modelUsage")
    parts: list[tuple[float, float, float, float | None, int]] = []
    names: list[tuple[float, str]] = []
    for name, u in per_model.items() if isinstance(per_model, dict) else []:
        inp, out = _first(u, "inputTokens"), _first(u, "outputTokens")
        if inp is None or out is None:
            continue
        cached = _first(u, "cacheReadInputTokens") or 0
        fresh = inp + (_first(u, "cacheCreationInputTokens") or 0)
        parts.append((fresh, out, cached, None, 1))
        names.append((fresh + out + cached, name))
    if parts:
        top = max(reversed(names), key=lambda n: n[0])[1]
        total = _measured(parts, top, turns)
        total["cost_usd"] = cost
        return total
    u = result.get("usage")
    inp, out = _first(u, "input_tokens"), _first(u, "output_tokens")
    if inp is None or out is None:
        return _not_reported("no_usage_in_result")
    part = (
        inp + (_first(u, "cache_creation_input_tokens") or 0),
        out,
        _first(u, "cache_read_input_tokens") or 0,
        cost,
        1,
    )
    return _measured([part], None, turns)


def _codex(objs: list[dict[str, Any]]) -> Usage:
    parts = []
    for o in objs:
        if o.get("type") != "turn.completed" or not isinstance(o.get("usage"), dict):
            continue
        inp, out = (
            _first(o["usage"], "input_tokens"),
            _first(o["usage"], "output_tokens"),
        )
        if inp is None or out is None:
            continue
        cached = min(_first(o["usage"], "cached_input_tokens") or 0, inp)
        parts.append((inp - cached, out, cached, None, 1))
    return _measured(parts, None) if parts else _not_reported("no_turn_completed_usage")


def _agent(objs: list[dict[str, Any]]) -> Usage:
    result = next((o for o in reversed(objs) if isinstance(o.get("usage"), dict)), None)
    if result is None:
        return _not_reported("no_usage_in_result")
    u = result["usage"]
    inp, out = (
        _first(u, "inputTokens", "input_tokens"),
        _first(u, "outputTokens", "output_tokens"),
    )
    if inp is None or out is None:
        return _not_reported("no_usage_in_result")
    part = (
        inp + (_first(u, "cacheWriteTokens", "cache_write_tokens") or 0),
        out,
        _first(u, "cacheReadTokens", "cache_read_tokens") or 0,
        None,
        1,
    )
    return _measured([part], result.get("model"), 1)


def _opencode(objs: list[dict[str, Any]]) -> Usage:
    parts: list[tuple[float, float, float, float | None, int]] = []
    for o in objs:
        part = o.get("part")
        if o.get("type") not in ("step_finish", "step-finish") and not (
            isinstance(part, dict) and part.get("type") == "step-finish"
        ):
            continue
        body = part if isinstance(part, dict) else o
        t = body.get("tokens")
        inp, out = _first(t, "input"), _first(t, "output")
        if inp is None or out is None:
            continue
        cache = (
            t.get("cache")
            if isinstance(t, dict) and isinstance(t.get("cache"), dict)
            else {}
        )
        parts.append(
            (
                inp + (_first(cache, "write") or 0),
                out,
                _first(cache, "read") or 0,
                _num(body.get("cost")),
                1,
            )
        )
    return _measured(parts, None) if parts else _not_reported("no_step_finish_tokens")


def _dsh(objs: list[dict[str, Any]]) -> Usage:
    parts: list[tuple[float, float, float, float | None, int]] = []
    for o in objs:
        if o.get("type") != "status" or o.get("phase") != "step_end":
            continue
        inp = _first(o.get("usage"), "inputTokens", "input_tokens")
        out = _first(o.get("usage"), "outputTokens", "output_tokens")
        if inp is not None and out is not None:
            parts.append((inp, out, 0, None, 1))
    return _measured(parts, None) if parts else _not_reported("no_step_end_usage")


def _agy(objs: list[dict[str, Any]]) -> Usage:
    init = next(
        (
            o
            for o in objs
            if o.get("event") == "init" and isinstance(o.get("init"), dict)
        ),
        None,
    )
    event = next(
        (
            o
            for o in reversed(objs)
            if o.get("event") == "result" and isinstance(o.get("result"), dict)
        ),
        None,
    )
    if event is None:
        return _not_reported("no_result_object")
    res = event["result"]
    u = res.get("usage")
    inp, out = _first(u, "input_tokens"), _first(u, "output_tokens")
    if inp is None or out is None:
        return _not_reported("no_usage_in_result")
    cached = _first(u, "cache_read_tokens") or 0
    if res.get("status") == "ERROR" and inp == 0 and out == 0 and cached == 0:
        return _not_reported("no_usage_in_result")
    turns = int(_num(res.get("num_turns")) or 1) or 1
    model = ((init or {}).get("init") or {}).get("model")
    return _measured([(inp, out, cached, None, turns)], model, turns)


_PARSERS = {
    "claude": _claude,
    "codex": _codex,
    "agent": _agent,
    "opencode": _opencode,
    "dsh": _dsh,
    "agy": _agy,
}


def parse_usage(engine: str, stdout: str) -> Usage:
    """Never raises; anything unrecognizable is `not_reported` with a reason code."""
    if engine in ("copilot", "muse"):
        return _not_reported("no_usage_output")
    parser = _PARSERS.get(engine)
    if parser is None:
        return _not_reported("unknown_executor")
    try:
        objs = json_objects(stdout)
        if not objs:
            return _not_reported("no_json_output")
        return parser(objs)
    except (TypeError, ValueError, KeyError):
        return _not_reported("unparseable_output")


def to_wire(usage: Usage) -> dict[str, Any] | None:
    """The `TaskResult.usage` fields of a measured figure, else None."""
    if usage.get("measurement") != "measured":
        return None
    keys = ("input_tokens", "output_tokens", "cached_input_tokens", "cost_usd", "model")
    return {k: usage[k] for k in keys}


def engine_usage_record(
    task_id: str,
    attempt: int,
    account_id: str,
    engine: str,
    seq: int,
    usage: Usage,
    model: str | None,
) -> dict[str, Any]:
    """One turn's usage in the spool record shape `check_usage_record` reads.

    The same record the container harness hook would append for the engine role, so one
    checker builds the API body. `run_key` is stable per attempt and turn: a re-read of
    the feed never double counts, and the API deduplicates on it.
    """
    payload: dict[str, Any] = {
        "task_id": task_id,
        "run_key": f"n1:{task_id}:{attempt}:engine:{seq}",
        "engine": engine,
        "model": usage.get("model") or model,
        "measurement": usage.get("measurement"),
    }
    for k in ("input_tokens", "output_tokens", "cached_input_tokens", "cost_usd"):
        if k in usage:
            payload[k] = usage[k]
    if usage.get("measurement") == "not_reported":
        payload["reason"] = usage.get("reason")
    return {
        "v": 1,
        "kind": "usage",
        "task_id": task_id,
        "attempt": attempt,
        "role": "engine",
        "account_id": account_id,
        "payload": payload,
    }


__all__ = ["Usage", "engine_usage_record", "parse_usage", "to_wire"]
