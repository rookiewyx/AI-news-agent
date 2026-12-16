"""Workflow health on throwaway databases and an offline, scripted model."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock

from app.agent.assistant import Assistant
from app.agent.harness_runtime import HarnessResult, HarnessRunError
from app.observability.run_metrics import summary, workflow_summary
from app.storage.store import Store
from app.workflow.report_queue import SCHEMA as QUEUE_SCHEMA
from app.workflow.research_jobs import ReportSpec, ResearchJobs, SCHEMA


class ExecutionMetricsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "metrics.sqlite3")

    def test_empty_store_and_legacy_results(self):
        blank = self.store.path.with_name("blank.sqlite3")
        blank.touch()
        empty = workflow_summary(Store(blank, read_only=True))
        self.assertEqual(empty, workflow_summary(self.store))
        self.assertEqual((empty["jobs"], empty["replan_rate"], empty["tokens"]), (0, 0, 0))
        self.assertTrue(all(step["p95_ms"] is None for step in empty["steps"]))
        with self.store.connection() as db:
            db.execute(SCHEMA)
            db.execute("""INSERT INTO research_jobs(id, request_id, topic, days, created_at, updated_at, status, result)
                          VALUES('legacy','rq','private',7,'','','approved',?)""",
                       (json.dumps({"answer": "private", "model_requests": 2, "tokens": 19}),))
        legacy = workflow_summary(self.store)
        self.assertEqual(legacy["status"]["approved"], 1)
        self.assertEqual((legacy["model_requests"], legacy["tokens"], legacy["usage"]["unknown"]), (2, 19, 19))
        self.assertNotIn("private", json.dumps(legacy))

    def test_latest_100_jobs_and_nearest_rank_over_terminal_steps_only(self):
        with self.store.connection() as db:
            db.execute("CREATE TABLE research_jobs(status TEXT, workflow TEXT, result TEXT)")
            db.execute("""INSERT INTO research_jobs VALUES('approved', NULL, '{"tokens":12345}')""")
            for i in range(1, 21):
                step = {"tool": "search", "attempts": 3 if i == 1 else 1, "ms": i,
                        "status": "done" if i < 20 else "failed", "query": "private",
                        "replans": [{"query": "private"}, {}] if i == 1 else []}
                plan = {"steps": [step, {"tool": "verify", "status": "pending", "attempts": 0, "ms": 0},
                                  {"tool": "private", "status": "done"}], "draft": "private"}
                db.execute("INSERT INTO research_jobs VALUES (?, ?, NULL)",
                           ("running" if i < 20 else "interrupted", json.dumps(plan)))
            db.executemany("INSERT INTO research_jobs VALUES ('pending', ?, NULL)", [(None,)] * 79)
            db.execute("INSERT INTO research_jobs VALUES ('pending', 'invalid', NULL)")
        metrics = workflow_summary(self.store)
        self.assertEqual((metrics["jobs"], metrics["tokens"]), (100, 0))
        self.assertEqual(metrics["status"], {"pending": 80, "running": 19, "interrupted": 1, "review": 0,
                                             "approved": 0, "queued": 0, "paused": 0, "cancelled": 0})
        search, _, _, verify = metrics["steps"]
        self.assertEqual((search["count"], search["p95_ms"], search["failed"]), (20, 19, 1))
        self.assertIsNone(verify["p95_ms"])
        self.assertEqual((metrics["retries"], metrics["replans"], metrics["replanned_jobs"]), (2, 2, 1))
        self.assertEqual(metrics["replan_rate"], 0.01)
        self.assertNotIn("private", json.dumps(metrics))

    def test_queue_state_without_double_counting_or_masking_committed_results(self):
        pairs = [("pending", None), ("interrupted", None), ("pending", "submitted"), ("running", "submitted"),
                 ("interrupted", "paused"), ("pending", "cancelled"), ("review", "cancelled"), ("approved", "paused")]
        with self.store.connection() as db:
            db.execute(SCHEMA)
            db.execute(QUEUE_SCHEMA)
            for i, (status, queue) in enumerate(pairs):
                attempt = "active" if status == "running" else None
                result = "{}" if status in ("review", "approved") else None
                db.execute("""INSERT INTO research_jobs(id,request_id,topic,days,created_at,updated_at,status,attempt,result)
                              VALUES(?,?,'private',7,'','',?,?,?)""", (i, i, status, attempt, result))
                if queue:
                    db.execute("INSERT INTO report_queue(job_id,state) VALUES(?,?)", (i, queue))
        metrics = workflow_summary(self.store)
        self.assertEqual(metrics["jobs"], len(pairs))
        self.assertEqual(metrics["status"], {"pending": 1, "running": 1, "interrupted": 1, "review": 1,
                                             "approved": 1, "queued": 1, "paused": 1, "cancelled": 1})

    def test_guard_uses_its_own_window_and_one_decision_per_turn(self):
        with self.store.connection() as db:
            self.store._log(db, "assistant", {"trace": [{"guard_decision": "accept"}]})
            for _ in range(95):
                self.store._log(db, "assistant", {})
            self.store._log(db, "assistant", {"trace": [{"guard_decision": "abstain"}, {"guard_decision": "accept"}]})
            for decision in ("abstain", "empty", "browse", "private"):
                self.store._log(db, "assistant", {"trace": [{}, {"guard_decision": decision}]})
            self.store._log(db, "assistant", {"snapshot": True, "trace": [{"guard_decision": "empty"}]})
            self.store._log(db, "collector", {"trace": [{"guard_decision": "empty"}]})
        metrics = workflow_summary(self.store)
        self.assertEqual(metrics["guard"], {"accept": 1, "abstain": 1, "empty": 1, "browse": 1, "untracked": 96})
        self.assertNotIn("private", json.dumps(metrics))

    async def test_resume_counts_reported_usage_once_even_for_invalid_plans(self):
        model = AsyncMock()
        model.configuration_error = ""
        model.model = "offline"
        claim = {"text": "未审核的草稿", "references": [{"number": 1, "quote": "统一快速回答和深度推理"}]}
        model.run.side_effect = [
            HarnessResult("invalid", [], [], 1, 4, {"cache_write": 4}),
            HarnessResult(json.dumps({"claims": [claim]}), [], [], 2, 10, {"input": 6, "output": 4}),
            HarnessRunError("private"),
            HarnessResult('{"supported":[true]}', [], [], 1, 5, {"cache_read": 3}),
        ]
        jobs = ResearchJobs(self.store, Assistant(self.store, model))
        jobs.initialize()
        job_id = jobs.create(ReportSpec(topic="GPT-5", request_id="metrics", planner="model"))["id"]
        self.assertEqual((await jobs.run(job_id))["status"], "interrupted")
        partial = workflow_summary(self.store)
        self.assertEqual((partial["failed_steps"], partial["model_requests"], partial["tokens"]), (1, 3, 14))
        for private in ("未审核的草稿", "GPT-5", "private"):
            self.assertNotIn(private, json.dumps(partial, ensure_ascii=False))
        self.assertEqual((await jobs.run(job_id))["status"], "review")
        await jobs.run(job_id)
        metrics = workflow_summary(self.store)
        self.assertEqual((metrics["jobs"], metrics["reused"], metrics["retries"], metrics["failed_steps"]),
                         (1, 3, 1, 0))
        self.assertEqual((metrics["model_requests"], metrics["tokens"]), (4, 19))
        self.assertEqual(metrics["usage"], {"input": 6, "output": 4, "cache_read": 3, "cache_write": 4, "unknown": 2})
        self.assertEqual(sum(metrics["guard"].values()), 0)
        self.assertEqual(summary(self.store)["groups"][0]["tokens"], 19)
