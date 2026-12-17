"""Durable multi-search and draft recovery with deterministic failure injection."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from app.agent.assistant import Assistant
from app.agent.harness_runtime import HarnessResult, HarnessRunError
from app.ingestion.catalog import ARXIV_SOURCE, make_article
from app.storage.store import Store
from app.workflow.research_jobs import ReportError, ReportSpec, ResearchJobs, SCHEMA
from app.workflow.research_plan import Workflow, confirmed, local_queries, parse_proposal, select_sources


def completion(payload, tokens=10):
    return HarnessResult(json.dumps(payload, ensure_ascii=False), [], [], 1, tokens)


CLAIMS = {"claims": [{"text": "两组结果相当。", "references": [
    {"number": 1, "quote": "Both groups achieved parity"}]}]}


class PlanTests(unittest.TestCase):
    def test_bound_and_preserve_terms(self):
        for topic in ("比较 Orion 和 Lumen 的优缺点", "Orion vs. Lumen", "Orion与Lumen的区别",
                      "Compare Orion and Lumen", "Orion、Lumen"):
            self.assertEqual(local_queries(topic), ["Orion", "Lumen"])
        self.assertEqual(local_queries("RAG 与 Agent 的协同应用"), ["RAG 与 Agent 的协同应用"])
        self.assertEqual(local_queries("X-1 vs Y.2 vs Z"), ["X-1", "Y.2", "Z"])
        self.assertEqual(local_queries("A、B、C、D"), ["A、B、C、D"])
        self.assertEqual(parse_proposal('{"queries":["Orion","Lumen"]}', "跟踪 Orion、Lumen"),
                         ["Orion", "Lumen"])

    def test_checked_translation_preserves_entity_and_rejects_scope_expansion(self):
        from app.workflow.research_team import decompose, related
        self.assertTrue(related("智能体记忆", "agent memory"))
        self.assertTrue(related("Orion-2", "Orion-2 results"))
        self.assertFalse(related("Orion 2", "Orion 3 results"))
        for query in ("Orion-3", "Orion-2 weather", "Orion-2 https://example.org", "Orion-2 ../secret"):
            self.assertFalse(related("Orion-2", query))
        with self.assertRaises(ValueError):
            decompose("Orion vs Lumen", '{"queries":["Orion"]}', None)

    def test_host_owns_scope_and_control_flow(self):
        for payload in [{"queries": ["Orion"], "days": 0}, {"queries": ["Lumen"], "tool": "exec"},
                        {"queries": ["Orion", "unrelated"]}, {"queries": ["Orion"]}, {"queries": []},
                        {"queries": ["Orion", "Orion"]}, {"queries": [1, 2]}, {"queries": [" "]},
                        {"queries": ["A", "B", "C", "D"]}]:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                parse_proposal(json.dumps(payload), "Orion vs Lumen")
        plan = Workflow.build(["X", "Y"])
        self.assertEqual(plan.steps[2].depends_on, ["search-1", "search-2"])
        plan.steps[0].status = "done"
        self.assertEqual(plan.next_step().id, "search-2")

    def test_round_robin_dedup_and_bound(self):
        plan = Workflow.build(["A", "B", "C"])
        for i, values in enumerate(["12345", "1236", "789"], 1):
            plan.batches[f"search-{i}"] = [{"id": v} for v in values]
        self.assertEqual([r["id"] for r in select_sources(plan)], list("17283"))


class ResumeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "reports.sqlite3")
        self.jobs = ResearchJobs(self.store, Assistant(self.store))
        self.jobs.initialize()

    def save(self, name="Orion", version=1, *, age=2):
        article = make_article(ARXIV_SOURCE, f"{name} findings", f"Both groups achieved parity at revision {version}.",
                               f"https://arxiv.org/abs/2611.{'22222' if name == 'Orion' else '33333'}v{version}",
                               (datetime.now(timezone.utc) - timedelta(days=age)).isoformat())
        self.store.refresh_report([({"key": "fixture", "state": "ok"}, [article])], 0, "test")

    def create(self, topic="Orion", **kwargs):
        return self.jobs.create(ReportSpec(topic=topic, request_id="unique-job", **kwargs))["id"]

    def model(self, *responses):
        self.harness = SimpleNamespace(configuration_error="", model="fixture", run=AsyncMock(side_effect=responses))
        self.jobs = ResearchJobs(self.store, Assistant(self.store, self.harness))

    async def test_parallel_workers_have_separate_scopes_and_share_one_ledger(self):
        self.save()
        self.save("Lumen")
        workers = []
        joined = asyncio.Event()

        async def runtime(system, prompt, *, operation, **options):
            self.assertNotIn("database", options)
            if operation == "report_plan":
                return completion({"queries": ["Orion", "Lumen"]})
            if operation == "research_worker":
                workers.append(json.loads(prompt))
                if len(workers) == 2:
                    joined.set()
                await asyncio.wait_for(joined.wait(), 4)
                return completion({"picks": [1]})
            if operation == "research_critic":
                return completion({"target": 2, "gap": "method"})
            if operation == "draft":
                return completion(CLAIMS)
            return completion({"supported": [True]})

        self.model()
        self.harness.run.side_effect = runtime
        result = await self.jobs.run(self.create("Orion vs Lumen", planner="team"))
        self.assertEqual(result["status"], "review", result["error"])
        self.assertEqual([s["role_status"] for s in result["steps"][:2]], ["selected", "selected"])
        self.assertEqual(len(result["steps"][1]["replans"]), 1)
        self.assertEqual(len(workers), 2)
        for worker in workers:
            self.assertEqual(len(worker["sources"]), 1)
            self.assertIn(worker["subject"], worker["sources"][0]["title"])
        self.assertEqual(result["execution"]["model_calls"], self.harness.run.await_count)
        self.assertIn("research_critic", [call.kwargs["operation"] for call in self.harness.run.await_args_list])

    async def test_adaptive_recovers_only_missing_subject(self):
        self.save()
        key = self.create("Orion vs Lumen", planner="adaptive")
        partial = await self.jobs.run(key)
        self.assertEqual(partial["status"], "interrupted")
        self.assertEqual([s["status"] for s in partial["steps"][:2]], ["done", "failed"])
        self.save("Lumen")
        self.jobs.initialize()
        result = await self.jobs.run(key)
        self.assertEqual(result["status"], "review", result["error"])
        self.assertEqual([s["attempts"] for s in result["steps"][:2]], [1, 2])
        self.assertTrue(result["steps"][0]["reused"])

    async def test_partial_retrieval_survives_restart_without_rereading_successes(self):
        self.save()
        key = self.create("Orion vs Lumen")
        pending = self.jobs.get(key)
        self.assertEqual(len(pending["steps"]), 5)
        partial = await self.jobs.run(key)
        self.assertEqual(partial["status"], "interrupted")
        self.assertEqual([s["status"] for s in partial["steps"]], ["done", "failed", "pending", "pending", "pending"])
        self.assertEqual(partial["sources"], [])
        self.save(version=2)
        self.save("Lumen")
        self.jobs.initialize()
        with patch.object(self.store, "find", wraps=self.store.find) as find:
            ready = await self.jobs.run(key)
        self.assertEqual(ready["status"], "review")
        self.assertEqual(find.call_count, 1)
        self.assertEqual(find.call_args.kwargs["query"], "Lumen")
        self.assertEqual([s["revision"] for s in ready["sources"]], [1, 1])
        self.assertEqual([s["attempts"] for s in ready["steps"]], [1, 2, 1, 1, 1])
        self.assertTrue(ready["steps"][0]["reused"])
        self.assertEqual(await self.jobs.run(key), ready)

    async def test_busy_retries_once_only_and_never_exposes_sql_errors(self):
        self.save()
        key = self.create()
        with patch.object(self.store, "find", side_effect=sqlite3.OperationalError("database is locked")) as find:
            failed = await self.jobs.run(key)
            self.assertEqual(find.call_count, 2)
            self.assertEqual(failed["steps"][0]["attempts"], 2)
        with patch.object(self.store, "find", side_effect=sqlite3.OperationalError("private-name")) as find:
            failed = await self.jobs.run(key)
            self.assertEqual(find.call_count, 1)
            self.assertNotIn("private-name", json.dumps(failed))
        ready = await self.jobs.run(key)
        self.assertEqual(ready["status"], "review")
        self.assertEqual(ready["steps"][0]["attempts"], 4)

    async def test_verifier_timeout_resumes_only_the_audit_no_tools_or_raw_draft_in_api(self):
        self.save()
        self.model(completion({"queries": ["Orion"]}, 4), completion(CLAIMS, 9),
                   HarnessRunError("private-error"), completion({"supported": [True]}, 8))
        key = self.create("Orion findings", planner="model")
        self.assertEqual(self.harness.run.await_count, 0)
        failed = await self.jobs.run(key)
        self.assertEqual(self.harness.run.await_count, 3)
        self.assertEqual((failed["status"], failed["stage"]), ("interrupted", "verify"))
        self.assertEqual(failed["plan_source"], "model")
        self.assertEqual(failed["planning_tokens"], 4)
        self.assertEqual(failed["steps"][0]["query"], "Orion")
        self.assertEqual(failed["steps"][-2]["status"], "done")
        self.assertEqual(failed["steps"][-1]["status"], "failed")
        private = json.dumps([failed, self.jobs.list(), self.store.runs()], ensure_ascii=False)
        for text in ("两组结果相当", "private-error"):
            self.assertNotIn(text, private)
        with self.assertRaises(ReportError):
            self.jobs.approve(key)
        self.jobs.initialize()
        with patch.object(self.store, "find", side_effect=AssertionError("must use snapshot")):
            done = await self.jobs.run(key)
        self.assertEqual(self.harness.run.await_count, 4)
        self.assertEqual(done["status"], "review")
        self.assertIn("两组结果相当。 [1]", done["answer"])
        self.assertEqual(done["tokens"], 21)
        self.assertTrue(all(s["reused"] for s in done["steps"][:-1]))
        self.assertEqual(done["steps"][-1]["attempts"], 2)
        self.assertEqual(self.harness.run.await_args_list[-1].args, self.harness.run.await_args_list[-2].args)
        for call in self.harness.run.await_args_list:
            self.assertNotIn("database", call.kwargs)
        self.assertNotIn("两组结果相当", json.dumps(self.store.runs(), ensure_ascii=False))
        with self.store.connection() as db:
            self.assertIsNone(json.loads(db.execute("SELECT workflow FROM research_jobs").fetchone()[0])["draft"])

    async def test_failed_generation_does_not_spend_another_attempt_until_requested(self):
        self.save()
        self.model(HarnessRunError("private"), completion(CLAIMS), completion({"supported": [True]}))
        key = self.create()
        failed = await self.jobs.run(key)
        self.assertEqual(failed["stage"], "draft")
        self.assertEqual(failed["status"], "interrupted")
        self.assertEqual(self.harness.run.await_count, 1)
        ready = await self.jobs.run(key)
        self.assertEqual(ready["status"], "review")
        self.assertEqual([s["attempts"] for s in ready["steps"]], [1, 1, 2, 1])
        self.assertEqual(self.harness.run.await_count, 3)

    async def test_rejected_model_plan_uses_only_original_topic(self):
        self.save()
        self.model(completion({"queries": ["other"], "days": 0}), completion(CLAIMS),
                   completion({"supported": [True]}))
        key = self.create(planner="model")
        with self.assertRaises(ReportError):
            self.create(planner="local")
        job = await self.jobs.run(key)
        self.assertEqual((job["status"], job["plan_source"]), ("review", "local"))
        self.assertTrue(job["plan_note"])
        self.assertEqual(job["steps"][0]["query"], "Orion")
        self.assertNotIn("other", json.dumps(job))

    async def test_legacy_job_keeps_pre_upgrade_snapshot(self):
        self.save()
        rows = self.store.find(query="Orion", demo=False)
        with self.store.connection() as db:
            db.execute("DROP TABLE research_jobs")
            db.execute(SCHEMA)
            db.execute("""INSERT INTO research_jobs(id,request_id,topic,days,created_at,updated_at,status,
                          snapshot_at,snapshot,attempt) VALUES ('old','old','Orion',7,'2026-01-01','2026-01-01',
                          'running','2026-01-01',?,'old-attempt')""", (json.dumps(rows),))
        self.jobs.initialize()
        self.assertEqual(self.jobs.get("old")["status"], "interrupted")
        with patch.object(self.store, "find", side_effect=AssertionError("old snapshot must survive")):
            job = await self.jobs.run("old")
        self.assertEqual(job["status"], "review")
        self.assertEqual(job["sources"][0]["title"], "Orion findings")
        self.assertTrue(job["steps"][1]["reused"])
        self.assertFalse(confirmed({"mode": "模型回答", "answer": "bad [9]", "evidence": job["sources"]}, rows))

    async def test_final_write_failure_rolls_back_review_and_metrics_together(self):
        self.save()
        before = self.store.runs()
        self.model(completion(CLAIMS), completion({"supported": [True]}), completion({"supported": [True]}))
        key = self.create()
        record = self.store._log

        def fail_after_log(db, kind, details):
            record(db, kind, details)
            raise sqlite3.OperationalError("simulated commit failure")

        with patch.object(self.store, "_log", side_effect=fail_after_log):
            failed = await self.jobs.run(key)
        self.assertEqual((failed["status"], failed["stage"]), ("interrupted", "verify"))
        self.assertEqual(failed["steps"][-1]["status"], "failed")
        self.assertEqual(self.store.runs(), before)
        self.assertEqual(failed["execution"]["tokens"], 20)
        self.assertFalse(failed["answer"])
        ready = await self.jobs.run(key)
        self.assertEqual(ready["status"], "review")
        self.assertEqual(ready["tokens"], 30)
        self.assertEqual(self.harness.run.await_count, 3)
        saved, *earlier = self.store.runs()
        self.assertEqual(earlier, before)
        self.assertEqual(saved["details"]["run_id"], ready["run_id"])

    async def test_stale_attempt_cannot_commit_or_cancel_the_new_run(self):
        key = self.create()
        stale = self.jobs._claim(key, "old")
        self.jobs.initialize()
        self.jobs._claim(key, "new")
        self.jobs._cancel(key, "old")
        with self.assertRaises(ReportError):
            self.jobs._checkpoint(stale, Workflow.build(["Orion"]), error="late write")
        self.assertEqual(self.jobs.get(key)["status"], "running")
        self.jobs._cancel(key, "new")
        self.assertEqual(self.jobs.get(key)["status"], "interrupted")

    async def test_cancel_during_verification_keeps_unpublished_draft(self):
        waiting = asyncio.Event()

        async def slow(*args, **kwargs):
            if "claims" in json.loads(args[1]):
                waiting.set()
                await asyncio.Event().wait()
            return completion(CLAIMS)

        self.save()
        self.model()
        self.harness.run.side_effect = slow
        key = self.create()
        running = asyncio.create_task(self.jobs.run(key))
        await asyncio.wait_for(waiting.wait(), 5)
        running.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await running
        failed = self.jobs.get(key)
        self.assertEqual((failed["stage"], failed["answer"]), ("verify", ""))
        self.assertEqual(failed["steps"][-1]["status"], "failed")
        self.model(completion({"supported": [True]}))
        ready = await self.jobs.run(key)
        self.assertEqual(self.harness.run.await_count, 1)
        self.assertEqual(ready["status"], "review")
