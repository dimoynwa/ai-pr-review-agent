"""In-process fake OpenAI-compatible server for offline tests (AC-25, NFR-8).

Serves ``POST /v1/chat/completions`` and ``POST /v1/embeddings`` on 127.0.0.1
and records every request as ``(path, authorization header, JSON body)``.
A chat request that offers tools is answered with a call to the first tool,
its arguments from ``tool_args(body)`` (default: no findings).

Manual check: ``uv run python tests/fake_openai.py [port]`` serves on
127.0.0.1:8001 and prints one line per request; set ``CHAT_BASE_URL`` to the
printed URL and ``CHAT_MODEL=openai:gpt-4o-mini``, then run a review.
"""

from __future__ import annotations

import base64
import json
import struct
import sys
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class FakeOpenAI:
    def __init__(self, reply: str = "Hello from fake", embedding_size: int | None = None,
                 tool_args: Callable[[dict[str, Any]], Any] = lambda body: {"findings": []},
                 port: int = 0, log: bool = False) -> None:
        self.reply = reply
        self.tool_args = tool_args
        # None means: honour the request's "dimensions", else 256.
        self.embedding_size = embedding_size
        self.requests: list[tuple[str, str | None, dict[str, Any]]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append((self.path, self.headers.get("Authorization"), body))
                if log:
                    print(f"POST {self.path} model={body.get('model')} tools={bool(body.get('tools'))}", flush=True)
                if self.path.endswith("/chat/completions"):
                    payload = fake._chat(body)
                elif self.path.endswith("/embeddings"):
                    payload = fake._embeddings(body)
                else:
                    self.send_error(404)
                    return
                data = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def _chat(self, body: dict[str, Any]) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": self.reply}
        if body.get("tools"):
            name = body["tools"][0]["function"]["name"]
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_fake", "type": "function",
                "function": {"name": name, "arguments": json.dumps(self.tool_args(body))}}]}
        return {
            "id": "chatcmpl-fake",
            "object": "chat.completion",
            "created": 0,
            "model": body["model"],
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if body.get("tools") else "stop",
                }
            ],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
        }

    def _embeddings(self, body: dict[str, Any]) -> dict[str, Any]:
        inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
        size = self.embedding_size or body.get("dimensions") or 256
        vector = [0.1] * size
        if body.get("encoding_format") == "base64":
            embedding: Any = base64.b64encode(struct.pack(f"<{size}f", *vector)).decode()
        else:
            embedding = vector
        return {
            "object": "list",
            "model": body["model"],
            "data": [
                {"object": "embedding", "index": i, "embedding": embedding}
                for i in range(len(inputs))
            ],
            "usage": {"prompt_tokens": 10, "total_tokens": 10},
        }

    def __enter__(self) -> FakeOpenAI:
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._server.shutdown()
        self._server.server_close()


if __name__ == "__main__":
    server = FakeOpenAI(port=int(sys.argv[1]) if len(sys.argv) > 1 else 8001, log=True)
    print(f"fake OpenAI at {server.base_url}", flush=True)
    server._server.serve_forever()
