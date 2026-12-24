"""Can this container's Muse run a shell command? Sent by `harness_probe.py` as `python3 -c`.

Offline and without a credential: a loopback stand-in for the Meta API asks the real CLI,
started with the arguments a session uses (`sys.argv[1:]`), to list a directory that holds
one marker file. Exit 0 only when the marker comes back as the tool's output; otherwise
exit 1 with what Muse said. Standard library only: it runs in the agent image.
"""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MARKER = "argus-muse-shell-probe"
TIMEOUT_S = 45


class FakeMeta(BaseHTTPRequestHandler):
    asked = False
    outputs: list[str] = []  # noqa: RUF012 - one probe per process

    def log_message(self, format: str, *args: object) -> None:
        return None

    def _reply(self, kind: str, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._reply("application/json", b'{"object": "list", "data": []}')

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if not self.path.endswith("/responses"):
            self._reply("application/json", b"{}")
            return
        for entry in json.loads(raw).get("input") or []:
            if entry.get("type") == "function_call_output":
                self.outputs.append(str(entry.get("output")))
        item: dict[str, Any]
        if FakeMeta.asked:
            item = {
                "type": "message",
                "id": "msg_1",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "OK", "annotations": []}],
            }
        else:
            FakeMeta.asked = True
            item = {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_1",
                "name": "bash",
                "arguments": json.dumps({"command": "ls", "description": "List"}),
                "status": "completed",
            }
        head = {
            "id": "resp_1",
            "object": "response",
            "created_at": 1,
            "model": "probe",
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
        }
        opened = {**head, "status": "in_progress", "output": []}
        done = {**head, "status": "completed", "output": [item]}
        events: list[dict[str, Any]] = [
            {"type": "response.created", "response": opened},
            {"type": "response.output_item.added", "output_index": 0, "item": item},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": done},
        ]
        for number, event in enumerate(events):
            event["sequence_number"] = number
        text = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        self._reply("text/event-stream", text.encode())


def main(argv: list[str]) -> int:
    workspace = Path(argv[argv.index("--workspace") + 1])
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / MARKER).touch()
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeMeta)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}/v1"
    try:
        run = subprocess.run(  # noqa: S603 - the fixed `muse exec` arguments, no shell
            [*argv, "--base-url", base, "List the files in this directory."],
            env={**os.environ, "META_API_KEY": "argus-offline-probe"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        print(f"muse did not run: {type(err).__name__}", file=sys.stderr)
        return 75  # no answer about the image: never remembered
    if any(MARKER in out for out in FakeMeta.outputs):
        print("muse ran a shell command")
        return 0
    said = " ".join(FakeMeta.outputs) or run.stderr[-300:] or f"exit {run.returncode}"
    print(f"muse cannot run a shell command: {said[:300]}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
