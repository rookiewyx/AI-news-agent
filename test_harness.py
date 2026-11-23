"""End-to-end checks with the real SDK/runtime and a local model fixture."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from main import create_app
from research_tools import MAX_CALLS, ResearchTools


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


@contextmanager
def local_model(next_reply):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            data = next_reply(self.path, payload)
            is_json = isinstance(data, dict)
            if is_json:
                data = json.dumps(data).encode()
            self.send_response(200)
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


class HarnessChecks(unittest.TestCase):
    def test_missing_key_degrades_to_local_retrieval(self):
        config = {"RADAR_AGENT_RUNTIME": "deepseek-harness", "DEEPSEEK_API_KEY": ""}
        with patch.dict("os.environ", config), TemporaryDirectory() as folder:
            with TestClient(create_app(database=Path(folder) / "radar.sqlite3", scheduler=False)) as client:
                state = client.get("/api/state").json()
                self.assertEqual(state["agent_runtime"], "deepseek-harness")
                self.assertFalse(state["model_enabled"])
                answer = client.post("/api/assistant", json={"question": "DeepSeek 论文"}).json()
                self.assertIn("DEEPSEEK_API_KEY", answer["reason"])
                self.assertEqual(answer["mode"], "本地检索")
                self.assertTrue(answer["evidence"])

    def test_shared_tool_budget(self):
        class TestStore:
            def find(self, **_kwargs):
                return []

        tools = ResearchTools(TestStore(), False)
        for _ in range(MAX_CALLS):
            self.assertEqual(tools.call("search_news", {"query": "RAG"}), {"evidence": []})
        self.assertIn("error", tools.call("search_news", {}))
        self.assertEqual(tools.calls, MAX_CALLS)

    @unittest.skipUnless(find_spec("deepseek_harness") and find_spec("mcp"), "requires optional Harness SDK")
    def test_real_runtime_calls_only_radar_tools_and_validates_result(self):
        requests = []

        def reply(path, payload):
            requests.append((path, payload))
            if len(requests) == 1:
                return model_stream({"type": "tool_use", "id": "toolu_radar", "name": "mcp__radar__search_news",
                                     "input": {"query": "DeepSeek", "days": 0}}, "tool_use")
            if len(requests) == 2:
                text = json.dumps({"claims": [
                    {"text": "DeepSeek-R1 研究了强化学习对模型推理的影响。", "references": [
                        {"number": 1, "quote": "涉及强化学习、冷启动数据和推理基准"},
                    ]},
                ]}, ensure_ascii=False)
            elif len(requests) in {3, 5}:
                text = '{"supported":[true]}' if len(requests) == 3 else '{"claims":[]}'
                return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                        "usage": {"input_tokens": 50, "output_tokens": 16, "cache_read_input_tokens": 10}}
            else:
                text = '{"claims":[{"text":"编造的引用","references":[{"number":99,"quote":"无效来源"}]}]}'
            return model_stream({"type": "text", "text": text}, "end_turn")

        with local_model(reply) as endpoint, TemporaryDirectory() as folder:
            config = {"RADAR_AGENT_RUNTIME": "deepseek-harness", "DEEPSEEK_API_KEY": "fixture-key",
                      "DEEPSEEK_BASE_URL": endpoint, "DSH_MODEL": "deepseek-v4-flash"}
            with patch.dict("os.environ", config):
                with TestClient(create_app(database=Path(folder) / "radar.sqlite3", scheduler=False)) as client:
                    first = client.post("/api/assistant", json={"question": "找一篇资料"}).json()
                    self.assertEqual(first["mode"], "模型回答", first)
                    self.assertEqual(first["runtime"], "deepseek-harness")
                    self.assertEqual(first["model_requests"], 3)
                    self.assertEqual(first["tokens"], 208)
                    self.assertIn("证据 [1]", first["answer"])
                    self.assertEqual(first["evidence"][0]["url"], "https://arxiv.org/abs/2501.12948")
                    rejected = client.post("/api/assistant", json={"question": "DeepSeek 论文"}).json()
                    self.assertEqual(rejected["mode"], "本地检索", rejected)
                    self.assertNotIn("[99]", rejected["answer"])

        self.assertEqual(len(requests), 5)
        for index, (path, payload) in enumerate(requests):
            self.assertTrue(path.endswith("/v1/messages"))
            expected = set() if index in {2, 4} else {"mcp__radar__search_news", "mcp__radar__list_saved"}
            self.assertEqual({tool["name"] for tool in payload.get("tools", [])}, expected)
        self.assertIn("tool_result", json.dumps(requests[1][1]["messages"]))


if __name__ == "__main__":
    unittest.main()
