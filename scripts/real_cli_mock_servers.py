"""Zero-dependency local mock HTTP/SSE model servers for real-CLI E2E verification.

Implements:
  - `MockAnthropicServer`: Anthropic Messages API (`POST /v1/messages`, SSE + JSON, `/count_tokens`)
  - `MockOpenAIResponsesServer`: OpenAI Responses API (`POST /v1/responses`, SSE streaming)

Supports per-turn `input_tokens`, dynamic queue control (`set_script` / `clear_script`),
and condition-based `wait_for_requests()` for async panel wakeup verification.
Pure Python 3.12 standard library only (zero API keys, zero network calls).
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


def build_anthropic_sse(
    blocks: list[dict[str, Any]],
    stop_reason: str,
    msg_id: str,
    model: str,
    *,
    input_tokens: int = 120,
) -> bytes:
    """Encode a complete Anthropic Messages SSE response stream."""
    chunks: list[str] = []

    def emit(event: str, payload: dict[str, Any]) -> None:
        chunks.append(f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n")

    emit(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {
                    "input_tokens": input_tokens,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "output_tokens": 1,
                },
            },
        },
    )
    for idx, blk in enumerate(blocks):
        if blk["type"] == "text":
            emit("content_block_start", {"type": "content_block_start", "index": idx, "content_block": {"type": "text", "text": ""}})
            emit("content_block_delta", {"type": "content_block_delta", "index": idx, "delta": {"type": "text_delta", "text": blk["text"]}})
            emit("content_block_stop", {"type": "content_block_stop", "index": idx})
        elif blk["type"] == "tool_use":
            emit(
                "content_block_start",
                {"type": "content_block_start", "index": idx, "content_block": {"type": "tool_use", "id": blk["id"], "name": blk["name"], "input": {}}},
            )
            emit(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": idx,
                    "delta": {"type": "input_json_delta", "partial_json": json.dumps(blk["input"], ensure_ascii=False)},
                },
            )
            emit("content_block_stop", {"type": "content_block_stop", "index": idx})
    emit("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None}, "usage": {"output_tokens": 24}})
    emit("message_stop", {"type": "message_stop"})
    return "".join(chunks).encode("utf-8")


def build_openai_responses_function_sse(
    call_id: str,
    name: str,
    arguments_json: str,
    resp_id: str,
    *,
    input_tokens: int = 140,
) -> bytes:
    """Encode an OpenAI Responses API SSE stream emitting a single function_call."""
    fc_item = {
        "id": f"fc_{call_id}",
        "type": "function_call",
        "status": "completed",
        "call_id": call_id,
        "name": name,
        "arguments": arguments_json,
    }
    events = [
        {"type": "response.created", "response": {"id": resp_id, "object": "response", "status": "in_progress", "output": []}},
        {"type": "response.output_item.added", "output_index": 0, "item": {**fc_item, "status": "in_progress", "arguments": ""}},
        {"type": "response.function_call_arguments.delta", "item_id": f"fc_{call_id}", "output_index": 0, "delta": arguments_json},
        {"type": "response.function_call_arguments.done", "item_id": f"fc_{call_id}", "output_index": 0, "arguments": arguments_json},
        {"type": "response.output_item.done", "output_index": 0, "item": fc_item},
        {
            "type": "response.completed",
            "response": {
                "id": resp_id,
                "object": "response",
                "status": "completed",
                "output": [fc_item],
                "usage": {"input_tokens": input_tokens, "output_tokens": 22, "total_tokens": input_tokens + 22},
            },
        },
    ]
    return "".join(f"event: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n" for ev in events).encode("utf-8")


def build_openai_responses_text_sse(text: str, resp_id: str, *, input_tokens: int = 160) -> bytes:
    """Encode an OpenAI Responses API SSE stream emitting an assistant text message."""
    msg_item = {
        "id": f"msg_{resp_id}",
        "type": "message",
        "status": "completed",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }
    events = [
        {"type": "response.created", "response": {"id": resp_id, "object": "response", "status": "in_progress", "output": []}},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"id": f"msg_{resp_id}", "type": "message", "status": "in_progress", "role": "assistant", "content": []},
        },
        {
            "type": "response.content_part.added",
            "item_id": f"msg_{resp_id}",
            "output_index": 0,
            "content_index": 0,
            "part": {"type": "output_text", "text": "", "annotations": []},
        },
        {"type": "response.output_text.delta", "item_id": f"msg_{resp_id}", "output_index": 0, "content_index": 0, "delta": text},
        {"type": "response.output_text.done", "item_id": f"msg_{resp_id}", "output_index": 0, "content_index": 0, "text": text},
        {
            "type": "response.content_part.done",
            "item_id": f"msg_{resp_id}",
            "output_index": 0,
            "content_index": 0,
            "part": {"type": "output_text", "text": text, "annotations": []},
        },
        {"type": "response.output_item.done", "output_index": 0, "item": msg_item},
        {
            "type": "response.completed",
            "response": {
                "id": resp_id,
                "object": "response",
                "status": "completed",
                "output": [msg_item],
                "usage": {"input_tokens": input_tokens, "output_tokens": 18, "total_tokens": input_tokens + 18},
            },
        },
    ]
    return "".join(f"event: {ev['type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n" for ev in events).encode("utf-8")


class MockAnthropicServer:
    """Scripted local Anthropic Messages API server for real Claude Code runs."""

    def __init__(self, script: list[dict[str, Any]] | None = None) -> None:
        self._queue: deque[dict[str, Any]] = deque(script or [])
        self.main_requests: list[dict[str, Any]] = []
        self._cond = threading.Condition()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def set_script(self, actions: list[dict[str, Any]]) -> None:
        with self._cond:
            self._queue = deque(actions)

    def clear_script(self) -> None:
        with self._cond:
            self._queue.clear()

    def wait_for_requests(self, min_count: int, timeout: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._cond:
            while len(self.main_requests) < min_count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    def __enter__(self) -> MockAnthropicServer:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                del fmt, args

            def _send(self, code: int, content_type: str, data: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                self._send(200, "application/json", b"{}")

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
                if "/count_tokens" in self.path:
                    self._send(200, "application/json", b'{"input_tokens": 120}')
                    return
                if "/v1/messages" not in self.path:
                    self._send(200, "application/json", b"{}")
                    return

                is_stream = bool(body.get("stream"))
                model = str(body.get("model") or "claude-sonnet-4-5-20250929")
                if not (body.get("tools") or []):
                    blocks = [{"type": "text", "text": "ok"}]
                    if is_stream:
                        self._send(200, "text/event-stream", build_anthropic_sse(blocks, "end_turn", "msg_aux", model))
                    else:
                        payload = {
                            "id": "msg_aux",
                            "type": "message",
                            "role": "assistant",
                            "model": model,
                            "content": blocks,
                            "stop_reason": "end_turn",
                            "stop_sequence": None,
                            "usage": {"input_tokens": 12, "output_tokens": 4},
                        }
                        self._send(200, "application/json", json.dumps(payload).encode("utf-8"))
                    return

                with parent._cond:
                    turn_idx = len(parent.main_requests)
                    parent.main_requests.append(body)
                    action = parent._queue.popleft() if parent._queue else {"type": "text", "text": "done"}
                    parent._cond.notify_all()

                in_tok = int(action.get("input_tokens") or 120)
                if action["type"] == "tool_use":
                    blocks = [{"type": "tool_use", "id": action["id"], "name": action["name"], "input": action["input"]}]
                    stop_reason = "tool_use"
                else:
                    blocks = [{"type": "text", "text": str(action.get("text") or "done")}]
                    stop_reason = "end_turn"

                msg_id = f"msg_main_{turn_idx + 1}"
                if is_stream:
                    self._send(200, "text/event-stream", build_anthropic_sse(blocks, stop_reason, msg_id, model, input_tokens=in_tok))
                else:
                    payload = {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "model": model,
                        "content": blocks,
                        "stop_reason": stop_reason,
                        "stop_sequence": None,
                        "usage": {"input_tokens": in_tok, "output_tokens": 24},
                    }
                    self._send(200, "application/json", json.dumps(payload, ensure_ascii=False).encode("utf-8"))

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


class MockOpenAIResponsesServer:
    """Scripted local OpenAI Responses API server for real Codex CLI runs."""

    def __init__(self, script: list[dict[str, Any]] | None = None) -> None:
        self._queue: deque[dict[str, Any]] = deque(script or [])
        self.requests: list[dict[str, Any]] = []
        self._cond = threading.Condition()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def set_script(self, actions: list[dict[str, Any]]) -> None:
        with self._cond:
            self._queue = deque(actions)

    def clear_script(self) -> None:
        with self._cond:
            self._queue.clear()

    def wait_for_requests(self, min_count: int, timeout: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._cond:
            while len(self.requests) < min_count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True

    def __enter__(self) -> MockOpenAIResponsesServer:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                del fmt, args

            def _send(self, code: int, content_type: str, data: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                self._send(200, "application/json", b'{"data":[]}')

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
                with parent._cond:
                    turn_idx = len(parent.requests)
                    parent.requests.append(body)
                    action = parent._queue.popleft() if parent._queue else {"type": "text", "text": "done"}
                    parent._cond.notify_all()

                resp_id = f"resp_codex_{turn_idx + 1}"
                if action["type"] == "shell_call":
                    tool_names = [
                        str(t.get("name") or t.get("type") or "")
                        for t in (body.get("tools") or [])
                        if isinstance(t, dict)
                    ]
                    shell_tool = "exec_command"
                    for cand in ("exec_command", "shell_command", "shell", "local_shell"):
                        if cand in tool_names:
                            shell_tool = cand
                            break
                    cmd_str = str(action["command"])
                    if shell_tool == "exec_command":
                        args_obj: dict[str, Any] = {"cmd": cmd_str}
                    elif shell_tool == "shell_command":
                        args_obj = {"command": cmd_str}
                    else:
                        args_obj = {"command": ["bash", "-lc", cmd_str]}
                    in_tok = int(action.get("input_tokens") or 140)
                    data = build_openai_responses_function_sse(
                        str(action["call_id"]),
                        shell_tool,
                        json.dumps(args_obj, ensure_ascii=False),
                        resp_id,
                        input_tokens=in_tok,
                    )
                else:
                    in_tok = int(action.get("input_tokens") or 160)
                    data = build_openai_responses_text_sse(str(action.get("text") or "done"), resp_id, input_tokens=in_tok)

                self._send(200, "text/event-stream", data)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
