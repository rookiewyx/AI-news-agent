"""Research task regression tests. No SDK, network, user DB, or credentials."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError

from app.agent.assistant import Assistant
from app.agent.harness_runtime import HarnessResult
from app.ingestion.catalog import ARXIV_SOURCE, make_article
from app.storage.store import Store
from app.workflow.research_jobs import ReportError, ReportSpec, ResearchJobs


class ResearchJobTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "reports.sqlite3")
        self.assistant = Assistant(self.store)
        self.jobs = ResearchJobs(self.store, self.assistant)
        self.jobs.initialize()

    def add_paper(self, summary, *, version=1, age=0, revised=False):
        date = (datetime.now(timezone.utc) - timedelta(days=age)).isoformat()
        article = make_article(ARXIV_SOURCE, "A study on CosmosBench", summary,
                               f"https://arxiv.org/abs/2612.12345v{version}",
                               "" if revised else date, updated=date if revised else "")
        self.store.refresh_report([({"key": "fixture", "state": "ok"}, [article])], 0, "test")

    async def test_create_approve_export_and_retry_are_idempotent(self):
        spec = ReportSpec(topic="Agent", request_id="request-1")
        pending = self.jobs.create(spec)
        job_id = pending["id"]
        self.assertEqual(self.jobs.create(spec), pending)
        self.assertEqual(self.jobs.list(), [pending])
        with self.assertRaises(ReportError) as exc:
            self.jobs.create(ReportSpec(topic="Agent", days=30, request_id="request-1"))
        self.assertEqual(exc.exception.status_code, 409)
        with self.assertRaises(ReportError):
            self.jobs.approve(job_id)
        preview = await self.jobs.run(job_id)
        self.assertEqual(preview["status"], "review")
        self.assertEqual(preview["mode"], "本地检索")
        self.assertTrue(all(row["demo"] for row in preview["sources"]))
        self.assertEqual(await self.jobs.run(job_id), preview)
        with self.assertRaises(ReportError) as exc:
            self.jobs.export(job_id)
        self.assertEqual(exc.exception.status_code, 409)
        approved = self.jobs.approve(job_id)
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(self.jobs.approve(job_id), approved)
        self.assertEqual(await self.jobs.run(job_id), approved)
        self.assertEqual(len(self.store.runs()), 1)
        self.assertEqual(approved["run_id"], self.store.runs()[0]["details"]["run_id"])
        markdown = self.jobs.export(job_id)
        self.assertIn("历史样例", markdown)
        self.assertIn("北京时间", markdown)
        self.assertIn("[1]", markdown)
        self.assertIn(approved["sources"][0]["url"], markdown)
        self.jobs.initialize()
        self.assertEqual(self.jobs.export(job_id), markdown)

    async def test_empty_window_skips_model_and_explicit_retry_can_capture_a_revision(self):
        self.add_paper("Old publication", age=35)
        job_id = self.jobs.create(ReportSpec(topic="CosmosBench", request_id="weekly"))["id"]
        with patch.object(self.assistant, "run") as model:
            unavailable = await self.jobs.run(job_id)
            model.assert_not_called()
        self.assertEqual((unavailable["status"], unavailable["stage"]), ("interrupted", "collect"))
        all_id = self.jobs.create(ReportSpec(topic="CosmosBench", days=0, request_id="all"))["id"]
        self.assertEqual((await self.jobs.run(all_id))["status"], "review")
        self.add_paper("New revision", version=2, revised=True)
        report = await self.jobs.run(job_id)
        self.assertIn("New revision", report["answer"])
        self.assertEqual(report["sources"][0]["revision"], 2)
        self.assertNotEqual(report["sources"][0]["published_at"], report["sources"][0]["updated_at"])

    async def test_crash_preserves_revision_and_never_resumes_automatically(self):
        class SimulatedProcessExit(BaseException):
            pass

        self.add_paper("Original abstract")
        job_id = self.jobs.create(ReportSpec(topic="CosmosBench", request_id="resume"))["id"]
        with patch.object(self.assistant, "run", side_effect=SimulatedProcessExit):
            with self.assertRaises(SimulatedProcessExit):
                await self.jobs.run(job_id)
        saved = self.jobs.get(job_id)
        self.assertEqual((saved["status"], saved["stage"]), ("running", "draft"))
        self.add_paper("Replaced abstract", version=2, revised=True)
        fresh = ResearchJobs(Store(self.store.path), self.assistant)
        fresh.initialize()
        self.assertEqual(fresh.get(job_id)["status"], "interrupted")
        with patch.object(fresh.store, "find", side_effect=AssertionError("Unexpected new retrieval")):
            report = await fresh.run(job_id)
        self.assertEqual(report["sources"], saved["sources"])
        self.assertEqual(report["snapshot_at"], saved["snapshot_at"])
        self.assertIn("Original abstract", report["answer"])
        self.assertNotIn("Replaced", report["answer"])

    async def test_concurrent_claim_and_cancel(self):
        job_id = self.jobs.create(ReportSpec(topic="Agent", request_id="same-job"))["id"]
        entered = asyncio.Event()

        async def wait_for_cancel(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        with patch.object(self.assistant, "run", side_effect=wait_for_cancel):
            task = asyncio.create_task(self.jobs.run(job_id))
            await asyncio.wait_for(entered.wait(), 5)
            with self.assertRaises(ReportError) as exc:
                await self.jobs.run(job_id)
            self.assertEqual(exc.exception.status_code, 409)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.jobs.get(job_id)["status"], "interrupted")
        self.assertEqual((await self.jobs.run(job_id))["status"], "review")

    async def test_model_uses_frozen_evidence_without_tools_and_verifies_claim(self):
        self.add_paper("The study compared two datasets.")
        claim = {"text": "研究比较了两个数据集。", "references": [
            {"number": 1, "quote": "compared two datasets"},
        ]}
        model = AsyncMock()
        model.configuration_error = ""
        model.model = "fixture"
        model.run.side_effect = [
            HarnessResult(json.dumps({"claims": [claim]}), [], [], 1, 20),
            HarnessResult('{"supported":[true]}', [], [], 1, 10),
        ]
        jobs = ResearchJobs(self.store, Assistant(self.store, model))
        job_id = jobs.create(ReportSpec(topic="CosmosBench", request_id="model"))["id"]
        preview = await jobs.run(job_id)
        self.assertIn("研究比较了两个数据集。 [1]", preview["answer"])
        self.assertEqual(preview["tokens"], 30)
        self.assertEqual(model.run.await_count, 2)
        for call in model.run.await_args_list:
            self.assertNotIn("database", call.kwargs)

    async def test_rejects_unknown_sources_and_quotes_untrusted_markdown(self):
        self.add_paper("![external](https://example.invalid/pixel)")
        job_id = self.jobs.create(ReportSpec(topic="CosmosBench", request_id="scope"))["id"]
        with patch.object(self.assistant, "run", return_value={
            "answer": "untrusted", "evidence": [{"number": 99}], "mode": "模型回答",
        }):
            invalid = await self.jobs.run(job_id)
            self.assertEqual(invalid["status"], "interrupted")
            self.assertNotIn("untrusted", invalid["answer"])
        await self.jobs.run(job_id)
        self.jobs.approve(job_id)
        self.assertNotIn("![external]", self.jobs.export(job_id))

    def test_invalid_job_and_input(self):
        with self.assertRaises(ReportError) as exc:
            self.jobs.get("missing")
        self.assertEqual(exc.exception.status_code, 404)
        with self.assertRaises(ValidationError):
            ReportSpec(topic="    ", request_id="empty")
        with self.assertRaises(ValidationError):
            ReportSpec(topic="x", days=400, request_id="too-long")
        with self.assertRaises(ValidationError):
            ReportSpec(topic="x", request_id="../../")
