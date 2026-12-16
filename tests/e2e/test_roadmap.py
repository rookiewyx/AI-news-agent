"""Regressions specific to the retrieval, streaming and observability upgrade."""
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from app.observability.telemetry import Tracing
from main import create_app
from tests.fixtures.models import local_model, request_prompt, text_reply


class RoadmapTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "radar.sqlite3"
        settings = patch.dict("os.environ", {
            "DEEPSEEK_API_KEY": "",
            "RADAR_HYBRID": "0", "RADAR_OTLP_ENDPOINT": "",
        })
        settings.start()
        self.addCleanup(settings.stop)

    def client(self, handler=None, **settings):
        transport = httpx.MockTransport(handler) if handler else None
        return TestClient(create_app(database=self.database, transport=transport, scheduler=False, **settings))

    def test_sse_streams_only_verified_text_and_one_repair(self):
        stages = []

        def handler(_path, payload):
            input_data = request_prompt(payload)
            if "request" in input_data:
                stages.append("draft")
                row = input_data["request"]["local_evidence"][0]
                quote = row["summary"].replace("。", ".")
                data = {"claims": [
                    {"text": "这篇论文讨论强化学习。", "references": [{"number": row["number"], "quote": quote}]},
                    {"text": "不得展示的伪造结论", "references": [{"number": 99, "quote": "无效引用"}]},
                ]}
            elif "accepted_claims" in input_data:
                stages.append("repair")
                self.assertFalse(payload.get("tools"))
                self.assertEqual(input_data["accepted_claims"], ["这篇论文讨论强化学习。"])
                data = {"claims": []}
            else:
                stages.append("audit")
                self.assertFalse(payload.get("tools"))
                self.assertEqual(len(input_data["claims"]), 1)
                self.assertTrue(input_data["claims"][0]["references"][0]["quote"].endswith("。"))
                data = {"supported": [True]}
            return text_reply(json.dumps(data, ensure_ascii=False))

        with local_model(handler) as endpoint, patch.dict("os.environ", model_settings(endpoint)), self.client() as client:
            response = client.post("/api/assistant", json={"question": "DeepSeek 论文"},
                                   headers={"Accept": "text/event-stream"})
            response.raise_for_status()
            self.assertIn("text/event-stream", response.headers["content-type"])
            events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
            self.assertEqual(events[0]["event"], "retrieving")
            self.assertEqual(events[1]["event"], "verifying")
            self.assertEqual(events[-1]["event"], "done")
            chunks = "".join(event["text"] for event in events if event["event"] == "token")
            self.assertEqual(chunks, events[-1]["result"]["answer"])
            self.assertNotIn("伪造", chunks)
            self.assertEqual(stages, ["draft", "audit", "repair"])
            run = events[-1]["result"]["execution"]
            self.assertEqual(run["model_calls"], len(stages))
            self.assertEqual([e["stage"] for e in run["events"] if e["stage"].startswith("radar_")
                              and e["status"] == "started"], ["radar_verdict", "radar_repair"])

    def test_followup_rewrite_drops_old_citations(self):
        calls = []

        def handler(_path, payload):
            self.assertNotIn("[99]", json.dumps(payload, ensure_ascii=False))
            self.assertNotIn("陈旧证据正文", json.dumps(payload, ensure_ascii=False))
            if "request" not in request_prompt(payload):
                calls.append("rewrite")
                self.assertFalse(payload.get("tools"))
                return text_reply('{"query":"DeepSeek-R1"}')
            calls.append("draft")
            return text_reply('{"claims":[]}')

        history = [{"role": "user", "content": "DeepSeek 论文"},
                   {"role": "assistant", "content": "这篇论文研究推理。 [99]\n证据 [99]「陈旧证据正文」"}]
        with local_model(handler) as endpoint, patch.dict("os.environ", model_settings(endpoint)), self.client() as client:
            data = client.post("/api/assistant", json={"question": "这篇的研究对象是什么？", "history": history}).json()
            self.assertEqual(calls, ["rewrite", "draft"])
            self.assertEqual(data["execution"]["model_calls"], len(calls))
            self.assertIn("radar_query", [e["stage"] for e in data["execution"]["events"]])
            self.assertTrue(data["trace"][0]["rewritten"])
            self.assertIn("2501.12948", data["evidence"][0]["url"])

    def test_conditional_headers_survive_errors_and_restart(self):
        phase, calls = "initial", []

        def handler(request):
            if request.url.host != "openai.com":
                return httpx.Response(404)
            calls.append(dict(request.headers))
            if phase == "initial":
                return httpx.Response(200, text="<rss><channel/></rss>",
                                      headers={"ETag": '"radar-v1"', "Last-Modified": "Fri, 20 Nov 2026 01:00:00 GMT"})
            return httpx.Response(404 if phase == "error" else 304)

        with self.client(handler) as client:
            self.assertEqual(client.post("/api/refresh").json()["successful"], 1)
            phase = "error"
            self.assertEqual(client.post("/api/refresh").json()["successful"], 0)
        phase = "cached"
        with self.client(handler) as client:
            report = client.post("/api/refresh").json()
            self.assertEqual((report["successful"], report["added"]), (1, 0))
            self.assertTrue(report["sources"][0]["not_modified"])
        self.assertNotIn("if-none-match", calls[0])
        self.assertEqual(calls[-1]["if-none-match"], '"radar-v1"')
        self.assertEqual(calls[-1]["if-modified-since"], "Fri, 20 Nov 2026 01:00:00 GMT")

    @unittest.skipUnless(find_spec("opentelemetry") and find_spec("opentelemetry.sdk"), "requires optional telemetry")
    def test_trace_id_correlates_run_without_logging_question(self):
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        self.addCleanup(provider.shutdown)
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        with self.client(tracing=Tracing(provider)) as client:
            answer = client.post("/api/assistant", json={"question": "Private fixture query 83"}).json()
            run = client.get("/api/runs").json()[0]
            self.assertEqual(answer["trace_id"], run["details"]["trace_id"])
        spans = exporter.get_finished_spans()
        self.assertEqual({span.name for span in spans}, {"radar.assistant", "radar.retrieval"})
        self.assertEqual({f"{span.context.trace_id:032x}" for span in spans}, {answer["trace_id"]})
        self.assertNotIn("Private fixture query", str([span.attributes for span in spans]))


def model_settings(endpoint):
    return {"DEEPSEEK_API_KEY": "fixture-key", "DEEPSEEK_BASE_URL": endpoint, "DSH_MODEL": "deepseek-v4-flash"}
