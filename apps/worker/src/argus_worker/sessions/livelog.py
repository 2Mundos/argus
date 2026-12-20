"""Readable live-log lines of a native engine turn (task live log spec 3.8).

The turn's stdout arrives a line at a time; each line is decoded with the same parser the
outcome uses (`json_objects`) and turned into short lines in the format of the delegate's
`livelog.mjs`: the assistant's text, `▸ tool arg`, a bounded result or error and the
final status. Never the prompt, the reasoning, raw tool output or patch diffs. Lines are
redacted here (3.2 patterns and the turn's secret-looking env values) and again by the
relay and the API. Engines other than Claude, Codex and Agy give no lines.
"""

import json
import re
from collections import deque
from collections.abc import Callable, Mapping
from typing import Any

from argus_core.redact import redact

from argus_worker.sessions.failures import json_objects

LINE_MAX = 300
ARG_MAX = 120
RESULT_MAX = 200
BUFFER_MAX_LINES = 2000
STARTED_MAX = 5000
_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD", re.IGNORECASE)
_CODEX_BAD_STATUS = frozenset({"failed", "declined"})
_CODEX_RETRY = re.compile(r"^(?:Reconnecting\.\.\.|Falling back)")

Event = dict[str, Any]


def env_secrets(env: Mapping[str, str]) -> tuple[str, ...]:
    """Values of secret-looking variables, masked as exact secrets."""
    return tuple(
        v.strip()
        for k, v in env.items()
        if _SECRET_NAME.search(k) and len(v.strip()) >= 8
    )


def _cut(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def _one_line(s: object) -> str:
    return " ".join(str(s).split())


def _text_lines(text: str, secrets: tuple[str, ...]) -> list[str]:
    """`text` redacted before it is split, so no line break splits a secret."""
    rows = redact(text.replace("\r\n", "\n"), secrets)
    return [r for r in re.split(r"[\r\n]", rows) if r.strip()]


def _tool_args(args: object) -> str:
    if not isinstance(args, dict):
        return ""
    for k in ("command", "file_path", "path", "pattern", "url", "query", "description"):
        v = args.get(k)
        if isinstance(v, str) and v:
            return _cut(_one_line(v), ARG_MAX)
    try:
        dumped = json.dumps(args, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError):
        return ""
    return "" if dumped == "{}" else _cut(dumped, ARG_MAX)


def _result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            c["text"]
            for c in content
            if isinstance(c, dict) and isinstance(c.get("text"), str)
        )
    return ""


def claude_event_lines(
    ev: Event, secrets: tuple[str, ...], _state: dict[str, Any]
) -> list[str]:
    """Lines of one `claude -p --output-format stream-json` event."""
    msg = ev.get("message")
    blocks = msg.get("content") if isinstance(msg, dict) else None
    blocks = (
        [b for b in blocks if isinstance(b, dict)] if isinstance(blocks, list) else []
    )
    lines: list[str] = []
    match ev.get("type"):
        case "system" if ev.get("subtype") == "init":
            model = ev.get("model")
            lines.append(
                f"claude started ({_cut(model, 80)})"
                if isinstance(model, str)
                else "claude started"
            )
        case "assistant":
            for b in blocks:
                if b.get("type") == "text" and isinstance(b.get("text"), str):
                    lines += _text_lines(b["text"], secrets)
                elif b.get("type") == "tool_use":
                    args = _tool_args(b.get("input"))
                    name = str(b.get("name") or "tool")[:60]
                    lines.append(f"▸ {name} {args}" if args else f"▸ {name}")
        case "user":  # only tool results: the echoed prompt is never shown
            for b in blocks:
                if b.get("type") != "tool_result":
                    continue
                text = _cut(_one_line(_result_text(b.get("content"))), RESULT_MAX)
                if b.get("is_error"):
                    lines.append(f"  ✗ error: {text}")
                elif text:
                    lines.append(f"  ↳ {text}")
        case "result":
            if ev.get("is_error"):
                detail = ev.get("result") or ev.get("subtype") or ""
                lines.append(
                    f"claude finished with an error: {_cut(_one_line(detail), RESULT_MAX)}"
                )
            else:
                lines.append("claude finished")
        case _:
            pass
    return lines


def codex_event_lines(
    ev: Event, secrets: tuple[str, ...], state: dict[str, Any]
) -> list[str]:
    """Lines of one `codex exec --json` event; `state["started"]` holds the ids of
    items whose `▸` line was already shown."""
    started: set[str] = state.setdefault("started", set())
    lines: list[str] = []

    def message(e: object) -> str:
        text = e.get("message", "") if isinstance(e, dict) else (e or "")
        return _cut(_one_line(text), RESULT_MAX)

    def error_line(msg: object, prefix: str) -> str:
        if _CODEX_RETRY.match(_one_line(msg or "")):
            return f"codex error (retrying): {message(msg)}"
        return f"{prefix}: {message(msg)}"

    def call(item: Event, label: str) -> None:
        iid = item.get("id")
        if isinstance(iid, str):
            if iid in started:
                return
            if len(started) < STARTED_MAX:
                started.add(iid)
        lines.append(f"▸ {label}")

    kind = ev.get("type")
    if kind == "thread.started":
        lines.append("codex started")
    elif kind in ("item.started", "item.completed"):
        item = ev.get("item")
        if not isinstance(item, dict):
            return lines
        done = kind == "item.completed"
        bad = item.get("status") in _CODEX_BAD_STATUS
        match item.get("type"):
            case "agent_message" if done and isinstance(item.get("text"), str):
                lines += _text_lines(item["text"], secrets)
            case "command_execution" if isinstance(item.get("command"), str):
                call(item, f"shell {_cut(_one_line(item['command']), ARG_MAX)}")
                if done:
                    code = item.get("exit_code")
                    code = code if isinstance(code, int) else None
                    out = _cut(
                        _one_line(item.get("aggregated_output") or ""), RESULT_MAX
                    )
                    if bad or (code is not None and code != 0):
                        exit_part = f"exit {code} " if code is not None else ""
                        lines.append(f"  ✗ error: {exit_part}{out}".rstrip())
                    elif out:
                        lines.append(f"  ↳ {out}")
            case "file_change":
                changes = item.get("changes")
                paths = [
                    c["path"]
                    for c in (changes if isinstance(changes, list) else [])
                    if isinstance(c, dict) and isinstance(c.get("path"), str)
                ]
                call(
                    item, f"patch {_cut(_one_line(', '.join(paths)), ARG_MAX)}".rstrip()
                )
                if done and bad:
                    lines.append(f"  ✗ error: {item['status']}")
            case "mcp_tool_call" if isinstance(item.get("tool"), str):
                server = item.get("server")
                name = f"{server}/" if isinstance(server, str) and server else ""
                args = _tool_args(item.get("arguments"))
                label = _cut(name + item["tool"], 60)
                call(item, f"{label} {args}" if args else label)
                if done and (item.get("error") or bad):
                    detail = message(item.get("error")) or str(item.get("status"))
                    lines.append(f"  ✗ error: {detail}")
            case "web_search" if isinstance(item.get("query"), str):
                call(item, f"web_search {_cut(_one_line(item['query']), ARG_MAX)}")
            case "error" if done:
                lines.append(error_line(item.get("message"), "  ✗ error"))
            case _:
                pass  # reasoning, todo_list and unknown items are never shown
    elif kind == "error":
        lines.append(error_line(ev.get("message"), "codex error"))
    elif kind == "turn.failed":
        lines.append(f"codex finished with an error: {message(ev.get('error'))}")
    elif kind == "turn.completed":
        lines.append("codex finished")
    return lines


def agy_event_lines(
    ev: Event, secrets: tuple[str, ...], state: dict[str, Any]
) -> list[str]:
    """Lines of one `agy --output-format stream-json` event (port of `agyEventLines`
    in `packages/worker-tools/engines/livelog.mjs`)."""
    seen: set[str] = state.setdefault("seen", set())
    partial: str = state.setdefault("partial", "")
    lines: list[str] = []

    def emit(raw: str) -> None:
        for line in _text_lines(raw, secrets):
            if not line.strip() or line in seen:
                continue
            if len(seen) < STARTED_MAX:
                seen.add(line)
            lines.append(line)

    match ev.get("event"):
        case "init":
            init = ev.get("init")
            model = init.get("model") if isinstance(init, dict) else None
            lines.append(
                f"agy started ({_cut(model, 80)})"
                if isinstance(model, str) and model
                else "agy started"
            )
        case "step_update":
            step = ev.get("step_update")
            if not isinstance(step, dict):
                return lines
            delta = step.get("text_delta")
            step_type = step.get("step_type")
            if isinstance(delta, str) and delta and step_type != "user_input":
                partial += delta.replace("\r\n", "\n")
                cut_at = partial.rfind("\n")
                if cut_at >= 0:
                    emit(partial[:cut_at])
                    partial = partial[cut_at + 1 :]
                state["partial"] = partial
            elif (
                isinstance(step_type, str)
                and step_type not in ("user_input", "agent_response", "error_message")
                and step.get("state") == "DONE"
            ):
                tool_name = step.get("tool_name")
                name = (
                    tool_name if isinstance(tool_name, str) and tool_name else step_type
                )
                lines.append(f"agy step: {_cut(_one_line(name), RESULT_MAX)}")
        case "result":
            state["partial"] = ""
            if partial:
                emit(partial)
            res = ev.get("result")
            if isinstance(res, dict):
                if res.get("status") == "SUCCESS":
                    response = res.get("response")
                    if isinstance(response, str):
                        emit(response)
                    lines.append("agy finished")
                else:
                    detail = (
                        res.get("error")
                        or res.get("finished_reason")
                        or res.get("status")
                        or ""
                    )
                    lines.append(
                        f"agy finished with an error: {_cut(_one_line(redact(str(detail), secrets)), RESULT_MAX)}"
                    )
        case _:
            pass
    return lines


Formatter = Callable[[Event, tuple[str, ...], dict[str, Any]], list[str]]
FORMATTERS: dict[str, Formatter] = {
    "claude": claude_event_lines,
    "codex": codex_event_lines,
    "agy": agy_event_lines,
}


class LiveLines:
    """The live-log lines of a session's turns, waiting for the relay to take them.

    `begin` starts a turn (`running` until `end`), `feed` takes one stdout line.
    Bounded: past `BUFFER_MAX_LINES` the oldest lines go and are counted in `dropped`.
    Never raises into the turn.
    """

    def __init__(self) -> None:
        self.running = False
        self.turns = 0
        self.dropped = 0
        self._lines: deque[str] = deque()
        self._fmt: Formatter | None = None
        self._secrets: tuple[str, ...] = ()
        self._state: dict[str, Any] = {}

    def begin(self, engine: str, env: Mapping[str, str]) -> None:
        self._fmt = FORMATTERS.get(engine)
        self._secrets = env_secrets(env)
        self._state = {}
        self.running = True
        self.turns += 1

    def end(self) -> None:
        self.running = False

    @property
    def pending(self) -> int:
        return len(self._lines)

    def feed(self, raw: str) -> None:
        if self._fmt is None or not raw.lstrip().startswith("{"):
            return
        try:
            for ev in json_objects(raw):
                for line in self._fmt(ev, self._secrets, self._state):
                    self._add(_cut(redact(line, self._secrets), LINE_MAX))
        except Exception:  # the live log never affects the turn
            return

    def _add(self, line: str) -> None:
        if not line.strip():
            return
        self._lines.append(line)
        if len(self._lines) > BUFFER_MAX_LINES:
            self._lines.popleft()
            self.dropped += 1

    def take(self) -> list[str]:
        lines = list(self._lines)
        self._lines.clear()
        if self.dropped:
            lines.insert(0, f"… {self.dropped} lines dropped")
            self.dropped = 0
        return lines
