"""Offline HTTP contracts for scoped answers, report approval, feedback and metrics."""
import asyncio
from contextlib import contextmanager
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from app.agent.harness_runtime import HarnessResult, HarnessRuntime
from app.ingestion.catalog import SHANGHAI, Source, make_article
from app.observability.telemetry import Tracing
from app.tools.research_tools import cite
from main import create_app
from tests.fixtures.models import fixture_model


class AgentApiTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.database = Path(folder.name) / "api.sqlite3"
        settings = patch.dict("os.environ", {"RADAR_HYBRID": "0", "DEEPSEEK_API_KEY": ""})
        settings.start()
        self.addCleanup(settings.stop)

    @contextmanager
    def client(self, model=None):
        transport = httpx.MockTransport(lambda _: self.fail("Unexpected feed request"))
        app = create_app(database=self.database, transport=transport, scheduler=False, tracing=Tracing())
        with patch.object(HarnessRuntime, "from_env", return_value=model or HarnessRuntime("disabled", "")):
            with TestClient(app) as client:
                yield client

    def test_scope_checked_again_before_fallback_without_renumbering(self):
        source = Source("fixture", "Fixture", "", "models")
        records = [make_article(source, f"Atlas {name}", f"Test article {name}",
                                f"https://example.invalid/{name}", date)
                   for name, date in (("old", "2026-01-01T23:59:59+08:00"),
                                      ("allowed", "2026-01-02T00:00:00+08:00"),
                                      ("unsaved", "2026-01-02T00:00:01+08:00"))]
        # Simulate an invalid external tool result, even if the primary query was correct.
        rows = cite([row | {"demo": False, "saved": i != 2} for i, row in enumerate(records)])
        model = fixture_model(HarnessResult('{"claims":[]}', rows, [], 1),
                              HarnessResult('{"claims":[]}', rows[:1], [], 1))
        with self.client(model) as client, patch("app.agent.assistant.datetime") as clock:
            clock.now.return_value = datetime(2026, 1, 2, 12, tzinfo=SHANGHAI)
            store = client.app.state.workspace.store
            store.refresh_report([({"key": "fixture", "state": "ok"}, records)], 0, "test")
            for row in records[:2]:
                client.put("/api/bookmarks/" + row["id"], json={"saved": True}).raise_for_status()
            request = {"question": "今天我收藏的 Atlas 模型发布"}
            def approved_request():
                challenge = client.post("/api/assistant", json=request)
                self.assertEqual(challenge.status_code, 409)
                headers = {"X-Radar-Approval": challenge.json()["detail"]["token"]}
                return client.post("/api/assistant", json=request, headers=headers).raise_for_status().json()

            reply = approved_request()
            sent = model.run.await_args.kwargs
            self.assertTrue(sent["scope"].saved)
            self.assertTrue(sent["allow_saved"])
            self.assertEqual([row["title"] for row in sent["evidence"]], ["Atlas allowed"])
            self.assertEqual(reply["mode"], "本地检索")
            self.assertEqual(reply["evidence"], [rows[1]])
            self.assertIn("[2] Atlas allowed", reply["answer"])
            self.assertNotIn("unsaved", reply["answer"])
            empty = approved_request()
            self.assertEqual(empty["evidence"], [])
            self.assertIn("没有检索到相关证据", empty["answer"])

    def test_followup_rewrite_cannot_restore_prior_date_or_category(self):
        source = Source("fixture", "Fixture", "", "models")
        records = [make_article(source, f"Atlas {day}", "Example", f"https://example.invalid/{day}",
                                f"2026-01-0{day}T00:00:00+08:00") for day in (1, 2)]
        model = fixture_model(
            HarnessResult('{"query":"昨天的 Atlas 论文"}', [], [], 1, 10, {"input": 8, "output": 2}),
            HarnessResult('{"claims":[]}', cite([records[1] | {"demo": False}]), [], 2, 15, {"cache_read": 9}),
        )
        with self.client(model) as client, patch("app.agent.assistant.datetime") as clock:
            clock.now.return_value = datetime(2026, 1, 2, 12, tzinfo=SHANGHAI)
            client.app.state.workspace.store.refresh_report([({"key": "fixture", "state": "ok"}, records)], 0, "test")
            reply = client.post("/api/assistant", json={
                "history": [{"role": "user", "content": "昨天的 Atlas 论文"}],
                "question": "那今天的模型发布呢？",
            }).json()
            rewrite, draft = model.run.await_args_list
            self.assertNotIn("database", rewrite.kwargs)
            self.assertEqual(draft.kwargs["scope"].category, "models")
            self.assertEqual([item["title"] for item in draft.kwargs["evidence"]], ["Atlas 2"])
            self.assertEqual([call["operation"] for call in reply["calls"]], ["radar_query", "draft"])
            self.assertEqual((reply["model_requests"], reply["tokens"]), (3, 25))
            self.assertEqual(reply["usage"], dict(input=8, output=2, cache_read=9, cache_write=0, unknown=6))

    def test_report_http_idempotency_restart_and_approval(self):
        spec = {"topic": "DeepSeek", "request_id": "report-v1", "days": 7}
        with self.client() as client:
            pending = client.post("/api/reports", json=spec).json()
            self.assertEqual(pending["status"], "pending")
            self.assertEqual(client.post("/api/reports", json=spec).json(), pending)
            self.assertEqual(client.post("/api/reports", json=spec | {"days": 30}).status_code, 409)
            self.assertEqual(client.post("/api/reports", json=spec | {"days": 400}).status_code, 422)
            self.assertEqual(client.get("/api/reports/missing").status_code, 404)
            path = "/api/reports/" + pending["id"]
            self.assertEqual(client.post(path + "/approve").status_code, 409)
            preview = client.post(path + "/run").json()
            self.assertEqual(preview["status"], "review")
            self.assertEqual(client.post(path + "/run").json(), preview)
            self.assertEqual(client.get(path + "/export").status_code, 409)

        with self.client() as client:
            self.assertEqual(client.get("/api/reports").json(), [preview])
            self.assertEqual(client.get(path).json(), preview)
            self.assertEqual(client.get(path + "/export").status_code, 409)
            approved = client.post(path + "/approve").json()
            self.assertEqual(approved["status"], "approved")
            self.assertEqual(client.post(path + "/approve").json(), approved)
            self.assertEqual(client.post(path + "/run").json(), approved)
            export = client.get(path + "/export")
            self.assertIn("text/markdown", export.headers["content-type"])
            self.assertIn(preview["sources"][0]["url"], export.text)
            self.assertIn(pending["id"], export.headers["content-disposition"])
            self.assertEqual(client.get("/api/runs").json()[0]["details"]["run_id"], preview["run_id"])
            client.post("/api/assistant", json={"question": "DeepSeek 论文"}).raise_for_status()
            metrics = client.get("/api/metrics").json()
            self.assertEqual(metrics["runs"], 2)
            self.assertCountEqual([group["snapshot"] for group in metrics["groups"]], [False, True])

    def test_background_queue_pause_cancel_and_manual_resume_across_restart(self):
        spec = {"topic": "DeepSeek-R1 vs ReAct", "request_id": "background"}
        entered = Event()

        async def block(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        with self.client() as client, patch.object(client.app.state.workspace.assistant, "run", side_effect=block):
            def create(key):
                job = client.post("/api/reports", json=spec | {"request_id": key}).json()
                path = "/api/reports/" + job["id"]
                queued = client.post(path + "/enqueue")
                self.assertEqual(queued.status_code, 202)
                self.assertEqual(queued.json()["queue_state"], "queued")
                return path

            path = create(spec["request_id"])
            self.assertTrue(entered.wait(5))
            self.assertEqual(client.post(path + "/run").status_code, 409)
            self.assertEqual(client.post("/api/reports", json=spec).json()["queue_state"], "running")
            paused = client.post(path + "/pause").json()
            self.assertEqual(paused["queue_state"], "paused")
            self.assertTrue(paused["sources"])
            other = create("cancel-me")
            self.assertEqual(client.post(other + "/cancel").json()["queue_state"], "cancelled")
            self.assertEqual(client.post(other + "/enqueue").status_code, 409)
            self.assertEqual(client.post(other + "/approve").status_code, 409)
            metrics = client.get("/api/metrics/workflows").json()
            self.assertEqual((metrics["status"]["paused"], metrics["status"]["cancelled"]), (1, 1))
            self.assertNotIn("DeepSeek", json.dumps(metrics))

        with self.client() as client:
            self.assertEqual(client.get(path).json()["queue_state"], "paused")
            self.assertEqual(client.post(other + "/run").status_code, 409)
            self.assertEqual(client.post(path + "/enqueue").status_code, 202)
            deadline = monotonic() + 5
            while (job := client.get(path).json()).get("queue_state") in ("running", "queued"):
                self.assertLess(monotonic(), deadline)
                sleep(.02)
            self.assertEqual(job["status"], "review")
            self.assertTrue(all(s["reused"] for s in job["steps"][:3]))
            self.assertEqual(job["sources"], paused["sources"])
            self.assertEqual(client.get(path + "/export").status_code, 409)
            self.assertEqual(client.post(path + "/approve").json()["status"], "approved")
            self.assertEqual(client.get(path + "/export").status_code, 200)

    def test_feedback_updates_one_run_and_grouped_metrics_preserve_privacy(self):
        model = fixture_model(*(HarnessResult("private-output", [], [], 1, 11) for _ in range(4)))
        body = {"question": "private-input", "mode": "general",
                "history": [{"role": "user", "content": "private-history"}]}
        with self.client(model) as client:
            first = client.post("/api/assistant", json=body).json()
            second = client.post("/api/assistant", json=body).json()
            self.assertNotEqual(first["run_id"], second["run_id"])
            with patch("app.agent.assistant.PROMPT_VERSION", "next-prompt"):
                client.post("/api/assistant", json=body).raise_for_status()
            model.model = "fixture-v2"
            client.post("/api/assistant", json=body).raise_for_status()
            path = "/api/runs/" + first["run_id"] + "/feedback"
            for label in ("irrelevant", "helpful", "helpful"):
                client.put(path, json={"label": label}).raise_for_status()
            self.assertEqual(client.put(path, json={"label": "invalid"}).status_code, 422)
            self.assertEqual(client.put(path, json={"label": "date", "text": "private-comment"}).status_code, 422)
            self.assertEqual(client.put("/api/runs/missing/feedback", json={"label": "date"}).status_code, 404)
            metrics = client.get("/api/metrics").json()
            self.assertEqual(metrics["runs"], 4)
            groups = {(g["model"], g["prompt_version"]): g for g in metrics["groups"]}
            self.assertEqual(len(groups), 3)
            group = groups[("fixture-v1", first["prompt_version"])]
            self.assertEqual((group["runs"], group["model_answers"], group["tokens"]), (2, 2, 22))
            self.assertEqual(group["p95_ms"], max(first["duration_ms"], second["duration_ms"]))
            self.assertEqual(group["feedback"], {"helpful": 1})
            runs = client.get("/api/runs").json()
            self.assertNotIn("private-", json.dumps([runs, metrics]))
            self.assertEqual([row["details"]["run_id"] for row in runs if row["details"].get("feedback")],
                             [first["run_id"]])

    def test_health_is_local_and_index_optional(self):
        with self.client() as client:
            health = client.get("/api/health")
            self.assertEqual(health.status_code, 200)
            self.assertEqual(health.headers["Cache-Control"], "no-store")
            self.assertEqual(health.json()["status"], "ok")
            self.assertEqual(health.json()["index"]["state"], "disabled")
            self.assertEqual(health.json()["index"], client.get("/api/state").json()["index"])
            self.assertEqual(client.get("/api/metrics").json()["runs"], 0)
