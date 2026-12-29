"""A model behind HTTP for the tests: it speaks the Messages API and answers as each test scripts it.

``FakeModel(script)`` serves on a loopback port. ``script(request) -> reply``
gets each request's JSON and returns ``use(...)`` (tool calls), ``say(text)``
or ``(status, body)``. ``results(request)`` reads the tool results the runner
sent back last.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Tuple

_USAGE = {"input_tokens": 10, "output_tokens": 2}


def use(*calls: Tuple[str, Dict[str, Any]]) -> Dict[str, Any]:
    return {"id": "msg", "model": "served", "stop_reason": "tool_use", "usage": _USAGE, "content": [
        {"type": "tool_use", "id": f"call-{number}", "name": name, "input": args}
        for number, (name, args) in enumerate(calls)
    ]}


def say(text: str) -> Dict[str, Any]:
    return {"id": "msg", "model": "served", "stop_reason": "end_turn", "usage": _USAGE,
            "content": [{"type": "text", "text": text}]}


def results(request: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The tool results of the last turn; [] when it carries none."""
    content = request["messages"][-1]["content"]
    return [block for block in content if block.get("type") == "tool_result"] if isinstance(content, list) else []


def turns(request: Dict[str, Any]) -> int:
    """How often this conversation's model has answered so far."""
    return sum(1 for message in request["messages"] if message["role"] == "assistant")


class FakeModel:
    def __init__(self, script: Callable[[Dict[str, Any]], Any]) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.errors: List[str] = []
        lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with lock:
                    owner.requests.append(request)
                try:
                    reply = script(request)
                except Exception as exc:  # noqa: BLE001 - shown by the test, not lost in a thread
                    owner.errors.append(repr(exc))
                    reply = (400, {"type": "error", "error": {"type": "invalid_request_error", "message": repr(exc)}})
                status, body = reply if isinstance(reply, tuple) else (200, reply)
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
