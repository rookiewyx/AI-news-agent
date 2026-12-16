"""The same paragraph must survive retrieval, MCP, claim validation and a frozen report."""
from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from app.agent.harness_runtime import HarnessResult, HarnessRuntime
from app.ingestion.catalog import ARXIV_SOURCE, make_article
from app.observability.telemetry import Tracing
from app.retrieval.evidence_check import bind_claims
from app.storage.store import Store
from app.tools.research_tools import ResearchTools
from main import create_app
from tests.fixtures.models import fixture_model


QUOTE = "ZirconFlow completed 82 trials."
HTML = f"""<article><section><h2>Methods</h2><p id="a1">We used OrbitRig for testing.</p>
<h2>Results</h2><p id="a2">{QUOTE}</p></section></article>"""
NOTE = {"title": "阅读偏好", "content": "prioritize-limitations [82]", "pinned": True}
QUESTION = {"question": "ZirconFlow"}
MEMORIES = "/api/memories"


class LibraryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "local.sqlite3"
        settings = patch.dict("os.environ", {"RADAR_HYBRID": "0", "RADAR_RERANK": "light"})
        settings.start()
        self.addCleanup(settings.stop)
        self.requests = []

    def revise(self, client, revision):
        record = make_article(ARXIV_SOURCE, "A fluid study", "A review of particle flow.",
                              f"https://arxiv.org/abs/2610.12345v{revision}", "2026-10-10")
        client.app.state.workspace.store.refresh_report([({"key": "arxiv", "state": "ok"}, [record])], 0, "test")
        return "/api/articles/" + record["id"] + "/fulltext"

    @contextmanager
    def client(self, model=None):
        def receive(request):
            self.requests.append(str(request.url))
            return httpx.Response(200, text=HTML)

        app = create_app(database=self.path, transport=httpx.MockTransport(receive), scheduler=False, tracing=Tracing())
        with patch.object(HarnessRuntime, "from_env", return_value=model or HarnessRuntime("disabled", "")):
            with TestClient(app) as client:
                yield client

    def test_demo_pins_the_tested_revision_and_reuses_it_after_restart(self):
        with self.client() as client:
            paper, = client.get("/api/articles?category=papers&q=DeepSeek").json()
            path = "/api/articles/" + paper["id"] + "/fulltext"
            self.assertEqual(client.post(path).json()["revision"], 1)
        with self.client() as client:
            self.assertEqual(client.post(path).json()["format"], "html")
            self.assertEqual(self.requests, ["https://arxiv.org/html/2501.12948v1"])

    def test_local_fulltext_reader_tools_and_frozen_report(self):
        with self.client() as client:
            path = self.revise(client, 1)
            self.assertEqual(client.get(path).status_code, 404)
            self.assertEqual(client.post("/api/articles/missing/fulltext").status_code, 404)
            self.assertEqual(client.post(path, headers={"origin": "https://example.org"}).status_code, 403)
            self.assertEqual(client.post(path).raise_for_status().json()["chunks"], 2)
            client.post(path).raise_for_status()
            self.assertEqual(self.requests, ["https://arxiv.org/html/2610.12345v1"])
            passage, = client.get(path + "?offset=1&limit=1").json()["passages"]
            self.assertEqual(passage["text"], QUOTE)
            self.assertEqual(client.get(path + "?limit=0").status_code, 422)
            row, = client.get("/api/articles?q=ZirconFlow").json()
            self.assertEqual(row["passage"], passage)
            self.assertEqual(row["paper"]["format"], "html")
            answer = client.post("/api/assistant", json=QUESTION).json()
            self.assertIn(QUOTE, answer["answer"])
            self.assertEqual(answer["trace"][0]["passage_hits"], 1)
            tools = ResearchTools(Store(self.path, read_only=True), False, answer["evidence"])
            for query, expected in [("OrbitRig", 2), ("ZirconFlow", 1)]:
                result, = tools.call("search_news", {"query": query, "days": 0})["evidence"]
                self.assertEqual(result["number"], expected)
            payload = {"topic": "ZirconFlow", "days": 0, "request_id": "paper"}
            job = client.post("/api/reports", json=payload).json()
            report = "/api/reports/" + job["id"]
            result = client.post(report + "/run").json()
            self.assertEqual(result["sources"][0]["passage"], passage)
            self.revise(client, 2)
            self.assertEqual(client.get(path).status_code, 404)
            self.assertEqual(client.get("/api/articles?q=ZirconFlow").json(), [])
            client.post(report + "/approve").raise_for_status()
            markdown = client.get(report + "/export").text
            self.assertIn(passage["url"], markdown)
            self.assertIn(QUOTE, markdown)

    def test_memory_settings_and_restart(self):
        with self.client() as client:
            self.assertEqual(client.get(MEMORIES).json(), {"items": [], "enabled": False})
            note = client.post(MEMORIES, json=NOTE).raise_for_status().json()
            path = MEMORIES + "/" + note["id"]
            self.assertEqual(client.post(MEMORIES, json=NOTE).json(), note)
            self.assertEqual(client.post("/api/assistant", json=QUESTION).json()["personal_context"], [])
            self.assertEqual(client.put(MEMORIES + "/settings", json={"enabled": "false"}).status_code, 422)
            client.put(MEMORIES + "/settings", json={"enabled": True}).raise_for_status()
        with self.client() as client:
            self.assertTrue(client.get("/api/state").json()["memory_enabled"])
            reply = client.post("/api/assistant", json=QUESTION).json()
            self.assertEqual(reply["personal_context"], [{"title": NOTE["title"], "content": "prioritize-limitations"}])
            self.assertEqual(reply["evidence"], [])
            self.assertNotIn("prioritize-limitations", reply["answer"])
            client.put(path, json=NOTE | {"pinned": False, "content": "DeltaFlux chart"}).raise_for_status()
            self.assertEqual(client.post("/api/assistant", json=QUESTION).json()["personal_context"], [])
            self.assertEqual(client.get(MEMORIES + "?q=deltaflux").json()["items"][0]["id"], note["id"])
            client.delete(path).raise_for_status()
            self.assertEqual(client.delete(path).status_code, 404)
            self.assertEqual(client.put(path, json=NOTE).status_code, 404)
            self.assertEqual(client.get(MEMORIES).json()["items"], [])

    def test_model_can_quote_a_passage_but_memory_cannot_be_a_source(self):
        def model_call(system, prompt, **options):
            if "claims" in json.loads(prompt):
                return HarnessResult('{"supported":[true]}', [], [], 1)
            rows = json.loads(prompt)["request"]["local_evidence"]
            draft = {"claims": [{"text": "完成了 82 次试验", "references": [{"number": 1, "quote": QUOTE}]}]}
            return HarnessResult(json.dumps(draft), rows, [], 1)

        model = fixture_model()
        model.run.side_effect = model_call
        with self.client(model) as client:
            path = self.revise(client, 1)
            client.post(path).raise_for_status()
            client.post(MEMORIES, json=NOTE).raise_for_status()
            client.put(MEMORIES + "/settings", json={"enabled": True}).raise_for_status()
            response = client.post("/api/assistant", json=QUESTION).json()
            self.assertEqual(response["mode"], "模型回答")
            self.assertIn("Results · 第 2 段", response["answer"])
            draft, audit = model.run.await_args_list
            self.assertEqual(json.loads(draft.args[1])["personal_context"], response["personal_context"])
            self.assertEqual(json.loads(audit.args[1])["sources"][0]["passage"]["text"], QUOTE)
            for fake in ["prioritize-limitations", "particle flow. ZirconFlow", "ZirconFlow completed 71 trials."]:
                claim = {"text": "待核对", "references": [{"number": 1, "quote": fake}]}
                self.assertEqual(bind_claims(json.dumps({"claims": [claim]}), response["evidence"]), ([], 1))
            spec = {"request_id": "snapshot", "topic": "ZirconFlow", "days": 0}
            report = "/api/reports/" + client.post("/api/reports", json=spec).json()["id"]
            self.assertEqual(client.post(report + "/run").json()["status"], "review")
            self.assertEqual(model.run.await_count, 4)
            for call in model.run.await_args_list[1:]:
                self.assertNotIn("prioritize-limitations", call.args[1])
            for url in ("/api/runs", "/api/metrics", "/api/state", report):
                self.assertNotIn("prioritize-limitations", client.get(url).text)

    def test_light_rerank_diagnostics_and_pagination(self):
        with self.client() as client:
            query = "Agent"
            result = client.post("/api/assistant", json={"question": query}).json()
            trace = result["trace"][0]
            self.assertEqual(trace["reranker"], "light")
            self.assertGreaterEqual(trace["rerank_count"], 2)
            path = "/api/articles?q=" + query
            first = client.get(path + "&limit=1").json()
            second = client.get(path + "&limit=1&offset=1").json()
            self.assertEqual(first + second, client.get(path + "&limit=2").json())
