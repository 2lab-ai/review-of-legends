"""The review's MCP server: how a model reaches the review tools.

One server per review, inside the daemon, on a loopback port the system picks.
It speaks MCP's Streamable HTTP transport (JSON-RPC over POST, plain JSON
answers, no event stream), so any MCP client can use it: llm_runner does, and
so can an agent CLI that takes an ``mcpServers`` file.

Each conversation partner (a reviewer, the orchestrator) is an *endpoint* with
its own bearer token and its own tools; what a token may call is decided by the
endpoint behind it. The token reaches the runner in a private file
(``write_client_config``), never in its arguments, and dies with the review.
``initialize`` starts a new conversation: it resets the endpoint's reading
budget, so a model that takes over from one that failed can read for itself.

Standard library only: the daemon runs on macOS's stock Python 3.9.
"""

from __future__ import annotations

import http.server
import json
import secrets
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

PATH = "/mcp"
SERVER_NAME = "review"
#: Newest first: the one answered to a client that asks for a version not listed.
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_BODY_BYTES = 4 * 1024 * 1024

_PARSE_ERROR, _INVALID_REQUEST, _NO_METHOD, _INVALID_PARAMS, _INTERNAL = -32700, -32600, -32601, -32602, -32603


class Endpoint:
    """What one token gives: tool definitions, their implementation, and what a new conversation resets.

    ``call(name, arguments)`` answers ``(text, is_error)`` and never raises for
    what a model sent. ``accepted()`` is true once what the conversation is for has
    been handed in: a call that still answers with an error then only asks for an
    addition, and the client is told so (``_meta``).
    """

    def __init__(
        self, definitions: List[Dict[str, Any]], call: Callable[[Any, Any], Tuple[str, bool]],
        reset: Optional[Callable[[], None]] = None, heard: Optional[Callable[[Any], None]] = None,
        accepted: Callable[[], bool] = lambda: False,
    ) -> None:
        self.definitions = definitions
        self.call = call
        self.reset = reset or (lambda: None)
        #: Told the ``_meta`` of each tool call: what the client says of itself.
        self.heard = heard or (lambda told: None)
        self.accepted = accepted


class ReviewServer:
    """The HTTP server of one review. ``close()`` ends it; every token is dead from then on."""

    def __init__(self, version: str = "", log: Callable[[str], None] = lambda message: None) -> None:
        self.version = version or "unknown"
        self.log = log
        self._endpoints: Dict[str, Endpoint] = {}
        self._lock = threading.Lock()
        self._http = _Server(("127.0.0.1", 0), _Handler)
        self._http.review = self
        self.url = f"http://127.0.0.1:{self._http.server_address[1]}{PATH}"
        threading.Thread(target=self._http.serve_forever, args=(0.05,), name="review-mcp", daemon=True).start()

    def add(self, endpoint: Endpoint) -> str:
        """The bearer token that opens ``endpoint``."""
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._endpoints[token] = endpoint
        return token

    def remove(self, token: str) -> None:
        with self._lock:
            self._endpoints.pop(token, None)

    def endpoint(self, authorization: str) -> Optional[Endpoint]:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer":
            return None
        found = None
        with self._lock:
            for known, endpoint in self._endpoints.items():
                if secrets.compare_digest(known.encode(), token.strip().encode("utf-8", "replace")):
                    found = endpoint
        return found

    def client_config(self, token: str) -> str:
        """The ``mcpServers`` JSON an MCP client reads to connect as ``token``."""
        return json.dumps({"mcpServers": {SERVER_NAME: {
            "type": "http", "url": self.url, "headers": {"Authorization": f"Bearer {token}"},
        }}})

    def close(self) -> None:
        with self._lock:
            self._endpoints.clear()
        self._http.shutdown()
        self._http.server_close()

    # ------------------------------------------------------------- protocol
    def answer(self, endpoint: Endpoint, message: Any) -> Optional[Dict[str, Any]]:
        """The JSON-RPC answer to one message; None for a notification, which gets none."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            return _error(None, _INVALID_REQUEST, "send one JSON-RPC 2.0 request")
        method, request_id = message["method"], message.get("id")
        if "id" not in message:
            return None
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method == "initialize":
            endpoint.reset()
            asked = params.get("protocolVersion")
            return _result(request_id, {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "review-of-legends", "version": self.version},
            })
        if method == "ping":
            return _result(request_id, {})
        if method == "tools/list":
            return _result(request_id, {"tools": endpoint.definitions})
        if method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str):
                return _error(request_id, _INVALID_PARAMS, "tools/call needs a name")
            try:
                endpoint.heard(params.get("_meta"))
                text, failed = endpoint.call(name, params.get("arguments") or {})
            except Exception as exc:  # noqa: BLE001 - one broken call must not end the conversation
                self.log(f"review tool {name[:60]!r} failed: {type(exc).__name__}: {exc}")
                return _error(request_id, _INTERNAL, "the tool failed")
            return _result(request_id, {
                "content": [{"type": "text", "text": text}], "isError": failed, **({"_meta": {"accepted": True}} if endpoint.accepted() else {})})
        return _error(request_id, _NO_METHOD, f"no method {method[:60]!r}")


def _result(request_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class _Server(http.server.ThreadingHTTPServer):
    review: ReviewServer

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A client that went away (a runner that was stopped) is no news; the default prints a traceback."""


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60  # seconds a connection may stand idle or a request may take to arrive; not how long a tool may run
    server: _Server

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base class names it
        """The daemon's log is one line per event, and a request line is none."""

    def _send(self, status: int, payload: Optional[Dict[str, Any]] = None) -> None:
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8", "replace")
        self.send_response(status)
        if body:
            self.send_header("Content-Type", "application/json")
        if status >= 400:
            # The request's body may still be unread: this connection cannot carry another one.
            self.send_header("Connection", "close")
            self.close_connection = True
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802 - http.server's name
        # A browser page sends an Origin; no MCP client of a review runs in one.
        if self.path != PATH or self.headers.get("Origin"):
            return self._send(404 if self.path != PATH else 403)
        endpoint = self.server.review.endpoint(self.headers.get("Authorization") or "")
        if endpoint is None:
            return self._send(401)
        length = self.headers.get("Content-Length") or ""
        if not length.isdigit() or int(length) > MAX_BODY_BYTES:
            return self._send(413 if length.isdigit() else 411)
        try:
            message = json.loads(self.rfile.read(int(length)).decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return self._send(400, _error(None, _PARSE_ERROR, "the body is no JSON"))
        answer = self.server.review.answer(endpoint, message)
        self._send(202) if answer is None else self._send(200, answer)

    def do_GET(self) -> None:  # noqa: N802
        self._send(405)  # no server-sent event stream and no session to end; the transport lets a server say so

    do_DELETE = do_GET  # noqa: N815
