"""Shared offline model fixtures for mocked and real Harness transports."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock


def fixture_model(*steps):
    return SimpleNamespace(model="fixture-v1", configuration_error="", run=AsyncMock(side_effect=steps))


def model_stream(content, stop):
    frames = [
        ("message_start", {"message": {"id": "msg_radar", "type": "message", "role": "assistant",
                                       "content": [], "model": "deepseek-v4-flash", "stop_reason": None,
                                       "stop_sequence": None, "usage": {"input_tokens": 50, "output_tokens": 0}}}),
        ("content_block_start", {"index": 0, "content_block": {**content, **(
            {"input": {}} if content["type"] == "tool_use" else {"text": ""})}}),
        ("content_block_delta", {"index": 0, "delta": (
            {"type": "input_json_delta", "partial_json": json.dumps(content["input"])} if content["type"] == "tool_use"
            else {"type": "text_delta", "text": content["text"]})}),
        ("content_block_stop", {"index": 0}),
        ("message_delta", {"delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 16}}),
        ("message_stop", {}),
    ]
    return "".join(f"event: {name}\ndata: {json.dumps({'type': name, **body})}\n\n" for name, body in frames).encode()


def text_reply(text):
    return model_stream({"type": "text", "text": text}, "end_turn")


def request_prompt(payload):
    content = payload["messages"][-1]["content"]
    if isinstance(content, list):
        content = next(block["text"] for block in content if block["type"] == "text")
    # Harness can append its own context after the application prompt.
    prompt, _ = json.JSONDecoder().raw_decode(content.lstrip())
    return prompt


@contextmanager
def local_model(next_reply):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            response = next_reply(self.path, payload)
            status, data = response if isinstance(response, tuple) else (200, response)
            is_json = isinstance(data, dict)
            if is_json:
                data = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json" if is_json else "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()
