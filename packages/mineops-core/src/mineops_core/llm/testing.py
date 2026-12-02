"""A deterministic, OpenAI-compatible HTTP server for tests.

It runs on a real socket in a background thread, so tests exercise the actual ``openai`` SDK
(HTTP, SSE parsing, retries) instead of mocking it. Behaviour is scripted with ``FakeReply``
objects queued in order; with an empty queue it answers ``"echo: <last user message>"``.
Every received request body is recorded for assertions.

    with FakeLLMServer() as srv:
        srv.queue(FakeReply(tool_calls=[("get_kpis", {"site": "FRN"})]))
        client = LLMClient(LLMSettings(provider="vllm", base_url=srv.base_url, model="fake"))
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class FakeReply:
    text: str | None = None
    tool_calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    raw_arguments: str | None = None  # send tool arguments verbatim (e.g. invalid JSON)
    status: int = 200  # non-200 -> error response (exercises retries / error mapping)
    delay_s: float = 0.0
    prompt_tokens: int = 11
    completion_tokens: int = 7


class FakeLLMServer:
    def __init__(self) -> None:
        self._replies: deque[FakeReply] = deque()
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # keep test output clean
                pass

            def do_GET(self) -> None:
                if self.path.endswith("/models"):
                    self._json(200, {"object": "list", "data": [{"id": "fake", "object": "model"}]})
                else:
                    self._json(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with server._lock:
                    server.requests.append(body)
                    reply = server._replies.popleft() if server._replies else None
                if reply is None:
                    last = next(
                        (m["content"] for m in reversed(body["messages"]) if m["role"] == "user"),
                        "",
                    )
                    reply = FakeReply(text=f"echo: {last}")
                if reply.delay_s:
                    time.sleep(reply.delay_s)
                if reply.status != 200:
                    self._json(reply.status, {"error": {"message": f"fake {reply.status}"}})
                    return
                if body.get("stream"):
                    self._stream(body, reply)
                else:
                    self._json(200, _completion(body, reply))

            def _json(self, status: int, obj: Any) -> None:
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _stream(self, body: dict[str, Any], reply: FakeReply) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for chunk in _chunks(body, reply):
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"

    def queue(self, *replies: FakeReply) -> None:
        with self._lock:
            self._replies.extend(replies)

    def __enter__(self) -> FakeLLMServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _args(reply: FakeReply, args: dict[str, Any]) -> str:
    return reply.raw_arguments if reply.raw_arguments is not None else json.dumps(args)


def _completion(body: dict[str, Any], reply: FakeReply) -> dict[str, Any]:
    calls = [
        {
            "id": f"call_{i}",
            "type": "function",
            "function": {"name": n, "arguments": _args(reply, a)},
        }
        for i, (n, a) in enumerate(reply.tool_calls)
    ]
    message: dict[str, Any] = {"role": "assistant", "content": reply.text}
    if calls:
        message["tool_calls"] = calls
    return {
        "id": "chatcmpl-fake",
        "object": "chat.completion",
        "created": 0,
        "model": body["model"],
        "choices": [
            {"index": 0, "message": message, "finish_reason": "tool_calls" if calls else "stop"}
        ],
        "usage": {
            "prompt_tokens": reply.prompt_tokens,
            "completion_tokens": reply.completion_tokens,
            "total_tokens": reply.prompt_tokens + reply.completion_tokens,
        },
    }


def _chunks(body: dict[str, Any], reply: FakeReply) -> list[dict[str, Any]]:
    def chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
        return {
            "id": "chatcmpl-fake",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": body["model"],
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }

    out = [chunk({"role": "assistant", "content": ""})]
    for word in (reply.text or "").split(" ") if reply.text else []:
        out.append(chunk({"content": word + " "}))
    for i, (name, args) in enumerate(reply.tool_calls):
        raw = _args(reply, args)
        half = len(raw) // 2  # split arguments across two deltas, as real servers do
        first = {"name": name, "arguments": raw[:half]}
        out.append(
            chunk({"tool_calls": [{"index": i, "id": f"call_{i}", "type": "function",
                                   "function": first}]})
        )  # fmt: skip
        out.append(chunk({"tool_calls": [{"index": i, "function": {"arguments": raw[half:]}}]}))
    out.append(chunk({}, "tool_calls" if reply.tool_calls else "stop"))
    if body.get("stream_options", {}).get("include_usage"):
        out.append(
            {
                "id": "chatcmpl-fake",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": body["model"],
                "choices": [],
                "usage": {
                    "prompt_tokens": reply.prompt_tokens,
                    "completion_tokens": reply.completion_tokens,
                    "total_tokens": reply.prompt_tokens + reply.completion_tokens,
                },
            }
        )
    return out
