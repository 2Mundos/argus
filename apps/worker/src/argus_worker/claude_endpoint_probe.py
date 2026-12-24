"""Can this container's Claude Code work against an endpoint that is not Anthropic's?

Sent by `harness_probe.py` as `python3 -c`, with one JSON argument: the session's own
argv, environment and, for a custom endpoint, the bridge it starts. Offline and without
a credential: a loopback model asks the real CLI to list a directory that holds one
marker file. Exit 0 only when the marker comes back as the tool's output. A local
endpoint is asked over the Messages API, a custom one over chat completions behind the
bridge. Standard library only: it runs in the agent image.
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MARKER = "argus-claude-endpoint-probe"
TIMEOUT_S = 50
MODEL_URL, BRIDGE_URL, WORKDIR = "@MODEL_URL@", "@BRIDGE_URL@", "@WORKDIR@"
CALL = {"command": "ls", "description": "List"}


def _sse(events: list[dict[str, Any]]) -> str:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


def messages_reply(ask: bool) -> str:
    """The Messages API stream of one Bash call, or of a closing text."""
    block: dict[str, Any] = {"type": "text", "text": ""}
    delta = {"type": "text_delta", "text": "OK"}
    if ask:
        block = {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(CALL)}
    usage = {"input_tokens": 1, "output_tokens": 1}
    message = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "probe",
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": usage,
    }
    stop = {"stop_reason": "tool_use" if ask else "end_turn", "stop_sequence": None}
    return _sse(
        [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": stop, "usage": usage},
            {"type": "message_stop"},
        ]
    )


def chat_reply(ask: bool) -> str:
    """The same turn as a chat-completions stream."""
    delta: dict[str, Any] = {"role": "assistant", "content": "OK"}
    if ask:
        call = {"name": "Bash", "arguments": json.dumps(CALL)}
        entry = {"index": 0, "id": "call_1", "type": "function", "function": call}
        delta = {"role": "assistant", "content": None, "tool_calls": [entry]}
    stop = "tool_calls" if ask else "stop"
    chunks = [
        {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": stop}]},
    ]
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"


def tool_outputs(body: dict[str, Any]) -> list[str]:
    """What the CLI sent back for its tool calls, in either protocol."""
    found = []
    for message in body.get("messages") or []:
        content = message.get("content")
        if message.get("role") == "tool":
            found.append(json.dumps(content))
        elif isinstance(content, list):
            found += [
                json.dumps(part.get("content"))
                for part in content
                if part.get("type") == "tool_result"
            ]
    return found


class FakeModel(BaseHTTPRequestHandler):
    outputs: list[str] = []  # noqa: RUF012 - one probe per process

    def log_message(self, format: str, *args: object) -> None:
        return None

    def _reply(self, kind: str, text: str) -> None:
        body = text.encode()
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._reply("application/json", "{}")

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = json.loads(raw or b"{}")
        path = self.path.partition("?")[0]
        if path.endswith("/count_tokens"):
            self._reply("application/json", '{"input_tokens": 1}')
            return
        outputs = tool_outputs(body)
        self.outputs.extend(outputs)
        # A side request (a title, a summary) offers no tools and gets plain text.
        ask = bool(body.get("tools")) and not outputs
        reply = chat_reply if path.endswith("/chat/completions") else messages_reply
        self._reply("text/event-stream", reply(ask))


def _fill(value: Any, names: dict[str, str]) -> Any:
    text = json.dumps(value)
    for name, real in names.items():
        text = text.replace(name, real)
    return json.loads(text)


def _run(spec: dict[str, Any], base: str, work: Path) -> str:
    """Start the bridge if there is one, then the CLI; what it said on failure."""
    names = {MODEL_URL: base, WORKDIR: str(work)}
    if bridge := _fill(spec["bridge"], names):
        for name, text in bridge["files"].items():
            (work / name).write_text(text)
        started = subprocess.run(  # noqa: S603 - the session's fixed launch script
            ["sh", "-c", bridge["launch"]],  # noqa: S607
            env={**os.environ, **bridge["env"]},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
            check=False,
        )
        port = started.stdout.strip()
        if started.returncode != 0 or not port.isdigit():
            return f"the bridge did not start: {started.stderr[-300:]}"
        names[BRIDGE_URL] = f"http://127.0.0.1:{port}"
    env = {**os.environ, **_fill(spec["env"], names)}
    Path(env["TMPDIR"]).mkdir(parents=True, exist_ok=True)
    listed = work / "listed"
    listed.mkdir()
    (listed / MARKER).touch()
    run = subprocess.run(  # noqa: S603 - the fixed session arguments, no shell
        _fill(spec["argv"], names),
        input="List the files in this directory.",
        cwd=listed,
        env=env,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_S,
        check=False,
    )
    return run.stderr[-300:] or run.stdout[-300:] or f"exit {run.returncode}"


def main(argv: list[str]) -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home = Path(os.environ["HOME"])
    home.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="claude-probe-", dir=home))
    try:
        said = _run(json.loads(argv[0]), f"http://127.0.0.1:{server.server_port}", work)
    except (OSError, subprocess.TimeoutExpired) as err:
        print(f"claude did not run: {type(err).__name__}", file=sys.stderr)
        return 1
    finally:
        with suppress(OSError, ValueError):  # no bridge, or it is already gone
            os.kill(int((work / "bridge.pid").read_text()), signal.SIGTERM)
    if any(MARKER in out for out in FakeModel.outputs):
        print("claude ran a shell command")
        return 0
    said = " ".join(FakeModel.outputs) or said
    print(f"claude cannot run a shell command: {said[:300]}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
