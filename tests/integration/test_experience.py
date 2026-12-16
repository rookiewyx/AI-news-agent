"""Offline reflection, privacy and latest-checkpoint tests."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from app.agent.assistant import Assistant, Question
from app.improvement.experience import experience_summary
from app.ingestion.catalog import Source, make_article
from app.observability.run_metrics import Feedback, record_feedback
from app.storage.store import Store
from app.workflow.report_queue import SCHEMA as QUEUE_SCHEMA
from app.workflow.research_jobs import ReportSpec, ResearchJobs


ZERO = {"coverage": 0, "aliases": 0, "precision": 0}


def counts(summary):
    return {row["code"]: row["count"] for row in summary["signals"]}


class ExperienceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "experience.db")

    def turn(self, **details):
        self.store.log("assistant", {"request_mode": "research", **details})

    def test_feedback_replaces_prior_vote_and_survives_restart_without_private_text(self):
        self.turn(run_id="private-id", question="private-question", reason="private-reason",
                  trace=[{"guard_decision": "abstain", "guard_reason": "missing_target",
                          "comparison": True, "query": "private-query", "policy_id": "private-policy"}])
        self.assertTrue(record_feedback(self.store, "private-id", Feedback(label="irrelevant")))
        before = experience_summary(self.store)
        self.assertEqual(before["priority"], {"coverage": 1, "aliases": 0, "precision": 1})
        self.assertEqual(counts(before), {"comparison_gap": 1, "missing_target": 1, "irrelevant": 1})
        self.assertNotIn("private", json.dumps(before))
        self.assertTrue(record_feedback(self.store, "private-id", Feedback(label="helpful")))
        after = experience_summary(Store(self.store.path, read_only=True))
        self.assertEqual(after["priority"], ZERO)
        self.assertEqual(counts(after), {"comparison_gap": 1, "missing_target": 1, "helpful": 1})
        self.assertEqual(after, experience_summary(self.store))
        self.assertEqual(len(self.store.runs()), 1)

    def test_evidence_context_limit_is_not_a_tool_failure_or_policy_vote(self):
        self.turn(trace=[{"node": "工具调用", "status": "context_limit", "query": "private"}] * 2)
        summary = experience_summary(self.store)
        self.assertEqual(counts(summary), {"tool_context_limit": 1})
        self.assertEqual(summary["priority"], ZERO)
        self.assertNotIn("private", json.dumps(summary))

    def test_latest_guard_and_deduplicated_signals(self):
        self.turn(run_id="same", feedback="irrelevant")
        self.turn(run_id="same", trace=[
            {"guard_decision": "empty"}, {"guard_decision": "accept"},
            {"node": "工具调用", "status": "invalid_arguments"},
            {"node": "工具调用", "status": "scope_conflict"},
            {"node": "DeepSeek Harness", "status": "fallback"},
            {"node": "证据校验", "accepted": 1, "total": 2},
            {"node": "证据修复", "accepted": 1},
        ], calls=[{"operation": "draft", "status": "incomplete"}])
        self.turn(trace=[{"node": "工具调用", "status": "no_results"},
                         {"node": "证据校验", "status": "fallback"}])
        self.turn(trace=[{"guard_decision": "abstain", "guard_reason": "low_support"}])
        summary = experience_summary(self.store)
        self.assertEqual(summary["turns"], 3)
        self.assertEqual(counts(summary), {
            "tool_error": 1, "generation_incomplete": 1, "claim_rejected": 1, "repair_hit": 1,
            "low_support": 1, "verifier_unavailable": 1,
        })
        self.assertEqual(summary["priority"], ZERO | {"aliases": 1})

    def test_successful_alias_read_is_distinct_from_failed_or_suppressed_retrieval(self):
        self.turn(trace=[{"guard_decision": "accept", "extra_reads": 1}])
        self.turn(trace=[{"guard_decision": "accept", "extra_reads": 0}])
        self.turn(trace=[{"guard_decision": "abstain", "guard_reason": "missing_target", "extra_reads": 1}])
        summary = experience_summary(self.store)
        self.assertEqual(counts(summary), {"alias_hit": 1, "missing_target": 1})
        self.assertEqual(summary["priority"], ZERO | {"aliases": 1, "coverage": 1})

    def test_limits_only_non_snapshot_research_and_ignores_unknown_fields(self):
        self.turn(feedback="irrelevant")
        with self.store.connection() as db:
            for _ in range(199):
                self.store._log(db, "assistant", {"request_mode": "research", "feedback": "citation"})
            db.execute("INSERT INTO runs(kind,time,details) VALUES('assistant','','invalid')")
        self.turn(trace=[None, {"guard_decision": [], "node": ["private"]}], feedback={"private": 1})
        self.turn(request_mode="general", feedback="other")
        self.turn(snapshot=True, feedback="helpful")
        self.store.log("refresh", {"request_mode": "research", "feedback": "date"})
        summary = experience_summary(self.store)
        self.assertEqual((summary["turns"], summary["jobs"]), (200, 0))
        self.assertEqual(counts(summary), {"citation": 199})
        self.assertEqual(summary["priority"], ZERO)
        self.assertNotIn("private", json.dumps(summary))

    async def test_real_replanned_report_and_research_chat_have_independent_windows(self):
        source = Source("test", "Offline", "", "engineering")
        rows = [make_article(source, title, "Test", f"https://example.invalid/{i}", "2025-01-01")
                for i, title in enumerate(("Agent scheduling", "模型上下文协议接入说明"))]
        self.store.refresh_report([({"key": "test", "state": "ok"}, rows)], 0, "test")
        assistant = Assistant(self.store)
        jobs = ResearchJobs(self.store, assistant)
        jobs.initialize()
        job = jobs.create(ReportSpec(topic="MCP", request_id="private", days=0))
        self.assertEqual((await jobs.run(job["id"]))["status"], "review")
        jobs.approve(job["id"])
        await assistant.run(Question(question="UnknownEdition-R72"))
        summary = experience_summary(self.store)
        self.assertEqual((summary["turns"], summary["jobs"]), (1, 1))
        self.assertEqual(counts(summary), {"replan_hit": 1, "no_candidates": 1})
        self.assertEqual(summary["priority"], ZERO | {"aliases": 2})
        raw = json.dumps(summary, ensure_ascii=False)
        self.assertNotIn("MCP", raw)
        self.assertNotIn("UnknownEdition", raw)

    def test_latest_job_checkpoint_excludes_queue_and_replaces_failure_after_resume(self):
        jobs = ResearchJobs(self.store, Assistant(self.store))
        jobs.initialize()
        plan = {"steps": [{"tool": "search", "status": "done", "query": "private-original"},
                          {"tool": "search", "status": "failed", "hits": 0,
                           "replans": [{"query": "private-rewrite", "hits": 0}]}],
                "calls": [{"operation": "report_plan", "status": "invalid"}], "draft": "private-draft"}
        with self.store.connection() as db:
            db.execute(QUEUE_SCHEMA)
            for i, state in enumerate((None, "paused", "cancelled", "submitted")):
                db.execute("""INSERT INTO research_jobs(id,request_id,topic,days,created_at,updated_at,status,workflow)
                              VALUES(?,?,'private-topic',7,'','','interrupted',?)""", (i, i, json.dumps(plan)))
                if state:
                    db.execute("INSERT INTO report_queue(job_id,state) VALUES(?,?)", (i, state))
            db.execute("""INSERT INTO research_jobs(id,request_id,topic,days,created_at,updated_at,status,attempt,workflow)
                          VALUES('live','live','private-topic',7,'','','running','active',?)""", (json.dumps(plan),))
        partial = experience_summary(self.store)
        self.assertEqual(partial["jobs"], 1)
        self.assertEqual(counts(partial), {"subject_gap": 1, "plan_fallback": 1})
        self.assertEqual(partial["priority"], ZERO | {"coverage": 1})
        plan["steps"][1].update(status="done", hits=1, replans=[{"query": "private", "hits": 1}])
        plan["steps"].append({"tool": "verify", "status": "failed"})
        with self.store.connection() as db:
            db.execute("UPDATE research_jobs SET workflow=? WHERE id='0'", (json.dumps(plan),))
        retry = experience_summary(self.store)
        self.assertEqual(counts(retry), {"plan_fallback": 1, "replan_hit": 1, "verify_interrupted": 1})
        self.assertEqual(retry["priority"], ZERO | {"aliases": 1})
        self.assertNotIn("private", json.dumps(retry))

    def test_legacy_schema_and_limit_on_recent_jobs(self):
        with self.store.connection() as db:
            db.execute("CREATE TABLE research_jobs(status TEXT)")
            db.execute("INSERT INTO research_jobs VALUES ('review')")
        self.assertEqual(experience_summary(self.store), dict(turns=0, jobs=0, signals=[], priority=ZERO))
        with self.store.connection() as db:
            db.execute("ALTER TABLE research_jobs ADD COLUMN workflow TEXT")
            plan = {"steps": [{"tool": "draft", "status": "failed"}]}
            db.executemany("INSERT INTO research_jobs VALUES('interrupted', ?)", [(json.dumps(plan),)] * 101)
            db.execute("INSERT INTO research_jobs VALUES('review','invalid')")
        summary = experience_summary(self.store)
        self.assertEqual(summary["jobs"], 99)
        self.assertEqual(counts(summary), {"draft_interrupted": 99})
