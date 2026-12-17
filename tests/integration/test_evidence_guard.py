"""Guard decisions, scope-only browsing and corrective report execution, entirely offline."""
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app.agent.agent_runtime import ExecutionLimits
from app.agent.assistant import Assistant, Question
from app.ingestion.catalog import Source, make_article
from app.observability.run_metrics import workflow_summary
from app.retrieval.evidence_guard import alternate_query, guard_rows
from app.retrieval.query_plan import plan_query
from app.storage.store import Store
from app.tools.research_tools import ResearchTools
from app.workflow.research_jobs import ReportSpec, ResearchJobs
from app.workflow.research_plan import parse_proposal


def article(title, **values):
    return {"title": title, "summary": "", **values}


class GuardTests(unittest.TestCase):
    def test_wrong_versions_cannot_be_rescued_by_any_score_or_metadata(self):
        for target, wrong in (("StreamKit 1.2", "StreamKit 1.20"),
                              ("StreamKit 1.2", "StreamKit 1.2.1"),
                              ("Orion2.5-7B", "Orion2.5-72B"),
                              ("Atlas-R3", "Atlas-R2")):
            with self.subTest(target=target):
                stats = {"page_distances": [0.02], "cross_scores": [9]}
                rows = [article(wrong, topics=[target], url="https://example.invalid/" + target)]
                self.assertEqual(guard_rows(target, rows, stats), [])
                self.assertEqual(stats, {"guard_decision": "abstain", "guard_reason": "missing_target",
                                         "guard_filtered": 1})

    def test_version_in_passage_and_comparison_coverage(self):
        first = article("Orion", passage={"text": "Orion-R3 performance"})
        second = article("HelioLab measurements")
        query = "Orion-R3 vs HelioLab"
        self.assertEqual(guard_rows(query, [first]), [])
        self.assertEqual(guard_rows(query, [first, second, article("a paper")]), [first, second])
        self.assertEqual(guard_rows("Orion-R3", [article("Orion R3")]), [article("Orion R3")])

    def test_semantic_coverage_reserves_one_slot_per_identity_and_preserves_rank(self):
        from app.retrieval.retrieval_policy import apply_policy
        plan = plan_query(Question(question="RAG 与 RLHF 分别用了什么？"), False)
        rows = [article(s, demo=False) for s in
                ("RAG", "Learning from people", "RAG methods", "Study", "RAG survey", "RLHF")]
        stats = {"cross_scores": [4, 3, 2, 1, 0, -1]}
        self.assertNotIn(rows[1], apply_policy(plan, None, "coverage", rows, dict(stats)))
        kept = apply_policy(plan, None, "coverage", rows, stats, model_hybrid=True)
        self.assertEqual(kept, [rows[i] for i in (0, 5, 1, 2, 3)])
        self.assertEqual((stats["reserved"], stats["filled"]), (2, 3))
        self.assertNotIn("cross_scores", stats)
        for partial in (rows[:-1], [*rows[:-1], dict(rows[-1], demo=True)]):
            self.assertEqual(apply_policy(plan, None, "coverage", partial, {"cross_scores": [9]},
                                         model_hybrid=True), [])
        self.assertFalse(guard_rows("RAG 与 RLHF", rows, reserve_and_fill=1))
        self.assertFalse(guard_rows("StreamKit 1.2", [article("StreamKit 1.20")], reserve_and_fill=5))

    def test_router_keeps_ambiguous_or_precise_questions_on_slow_path(self):
        from app.agent.assistant import fast_candidate
        high = dict(high_confidence=True)
        self.assertTrue(fast_candidate("RAG 的定义是什么？", high))
        self.assertFalse(fast_candidate("RAG 的定义是什么？", {}))
        for q in ("样本量多大？", "标准差是什么？", "请给确切值", "先查数据集再查方法", "Orion Lumen"):
            self.assertFalse(fast_candidate(q, high))
        self.assertFalse(fast_candidate("比较方法", dict(high, comparison=True)))

    def test_alias_targets_and_metrics_are_distinct(self):
        from app.retrieval.evidence_guard import requirements
        a = article("Retrieval Augmented Generation")
        b = article("RLHF experiments")
        c = article("模型上下文协议")
        question = "RAG 与 RLHF 和 MCP 各自的 top-1 及 pass@1 如何？"
        self.assertEqual(requirements(question).names, {"rag", "rlhf", "mcp"})
        self.assertFalse(requirements(question).versions)
        self.assertEqual(guard_rows(question, [a, b]), [])
        self.assertEqual(guard_rows(question, [a, b, c, article("top-1")]), [a, b, c])
        self.assertEqual(guard_rows("RAG 的非参数记忆是什么？", [a]), [a])

    def test_comparison_across_documents_keeps_version_owners(self):
        q = "QuillFerry 3.0 与 QuillFerry 3.1 各自的结果"
        rows = [article("QuillFerry 3.0"), article("QuillFerry 3.1")]
        self.assertEqual(guard_rows(q, rows), rows)
        self.assertEqual(guard_rows("QuillFerry 3.0 与 3.1 各自的结果", rows), rows)
        self.assertEqual(guard_rows(q, [rows[0], article("Other 3.1")]), [])
        rows = [article("Atlas-R1"), article("MCP")]
        for connector in ("和", "与", "以及", "再找", "分别", "反查"):
            self.assertEqual(guard_rows("Atlas-R1 " + connector + " MCP 的 top-1", rows), rows)

    def test_scores_are_per_candidate_and_aliases_are_bounded(self):
        a, b = article("Short speech samples"), article("A weather forecast")
        for stats in ({"page_distances": [.3, .65]}, {"cross_scores": [1, -8]}):
            self.assertEqual(guard_rows("声音数据集", [a, b], stats), [a])
        self.assertEqual(guard_rows("日落摄影", [a, b]), [])
        self.assertIn("MCP", alternate_query("模型上下文协议").upper())
        self.assertEqual(alternate_query("simple"), "")
        self.assertLessEqual(len(alternate_query("RAG " * 40)), 300)

    def test_scope_browse_and_rewrites_keep_the_original_target(self):
        browse = plan_query(Question(question="今天收藏里的论文有哪些？"), False)
        self.assertTrue(browse.scope.saved and browse.scope.after)
        self.assertEqual((browse.lexical, browse.scope.category), ("", "papers"))
        stats = {}
        self.assertTrue(browse.screen([article("Any paper")], stats))
        self.assertEqual(stats["guard_decision"], "browse")
        query = Question(question="那 2.8 呢？", history=[{"role": "user", "content": "OrionKit 2.7 的论文"}])
        plan = plan_query(query, False, rewritten="all papers")
        self.assertEqual(plan.screen([article("OrionKit 2.7"), article("Other 2.8")], {}), [])
        self.assertEqual(plan.screen([article("OrionKit 2.8")], {}), [article("OrionKit 2.8")])

    def test_tool_receipts_cannot_mix_queries_time_categories_or_targets(self):
        from app.tools.research_tools import RetrievalScope
        state = {"target": "Orion vs Lumen", "evidence": [], "policy_id": "standard",
                 "scope": RetrievalScope(after="2025-01-01", category="papers")}
        base = dict(demo=False, category="papers", published_at="2026-01-01", summary="")
        rows = [dict(base, number=n, title=name) for n, name in enumerate(
            ("RiverBench", "Other", "RiverBench", "RiverBench", "RiverBench"), 1)]
        rows[2]["published_at"] = "2024-01-01"
        rows[3]["category"] = "engineering"
        valid = {"args": {"query": "RiverBench", "days": 0}, "numbers": [1, 2, 3, 4]}
        malformed = {"args": {"query": "RiverBench", "unknown": 1}, "numbers": [5]}
        self.assertEqual(Assistant._checked_batches(state, [], rows, [valid, malformed]), rows[:1])
        self.assertEqual(Assistant._checked_batches(state, [], rows, []), [])
        self.assertEqual(Assistant._checked_batches(dict(state, exploring=True), [], rows, [valid]), [])
        state["scope"] = RetrievalScope(saved=True)
        rows[0]["saved"] = True
        self.assertFalse(Assistant._checked_batches(state, [], rows, [valid]))

    def test_verdict_rejects_metric_substitution_and_keeps_legacy_format(self):
        from app.retrieval.evidence_check import read_verdict
        self.assertEqual(read_verdict('{"supported":[true]}', 1), [True])
        self.assertEqual(read_verdict('{"supported":[true],"answers_question":false}', 1), [False])
        with self.assertRaises(ValueError):
            read_verdict('{"supported":[true],"answers_question":"true"}', 1)

    def test_model_planner_cannot_drop_version_or_name(self):
        for proposal in ("OrionKit", "3.0", "检索"):
            with self.assertRaises(ValueError):
                parse_proposal(json.dumps({"queries": [proposal]}), "OrionKit 3.0 检索")


class CorrectiveSearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "temp.db")
        self.jobs = ResearchJobs(self.store, Assistant(self.store))
        self.jobs.initialize()

    def save(self, *titles):
        items = [make_article(Source("test", "Synthetic", "", "engineering"), title, "Technical notes",
                              f"https://example.invalid/{i}", datetime.now(timezone.utc).isoformat())
                 for i, title in enumerate(titles)]
        self.store.refresh_report([({"key": "fixture", "state": "ok"}, items)], 0, "test")

    async def test_rejected_results_without_tool_budget_never_send_memory_or_call_model(self):
        self.save("Atlas-R1 agent", "Other engine agent")
        memory = Mock()
        memory.context.return_value = [{"title": "Local preference", "content": "private-text"}]
        model = SimpleNamespace(configuration_error="", model="fixture", run=AsyncMock())
        agent = Assistant(self.store, model, memory=memory, limits=ExecutionLimits(tools=0))
        query = "Atlas-R9 Agent"
        result = await agent.run(Question(question=query))
        self.assertEqual(result["evidence"], [])
        self.assertEqual(result["model_requests"], 0)
        self.assertIn("没有检索到相关证据", result["answer"])
        self.assertEqual(result["trace"][0]["guard_decision"], "abstain")
        self.assertNotIn("Atlas-R9", json.dumps(self.store.runs()))
        model.run.assert_not_awaited()
        self.assertEqual(result["personal_context"], memory.context.return_value)
        self.assertNotIn("private-text", result["answer"])
        self.assertNotIn("private-text", json.dumps(self.store.runs()))
        tools = ResearchTools(self.store, False)
        self.assertEqual(tools.execute("search_news", {"query": query}).code, "no_results")
        self.assertEqual(tools.evidence, [])

    async def test_alias_replans_after_weak_result_and_keeps_the_same_window(self):
        self.save("Agent scheduling", "模型上下文协议接入说明")
        job = self.jobs.create(ReportSpec(topic="MCP", request_id="weak"))
        with patch.object(self.store, "find", wraps=self.store.find) as find:
            result = await self.jobs.run(job["id"])
        self.assertEqual(result["status"], "review", result)
        self.assertEqual([s["title"] for s in result["sources"]], ["模型上下文协议接入说明"])
        first, second = [call.kwargs for call in find.call_args_list]
        self.assertNotEqual(first["query"], second["query"])
        for name in ("demo", "after", "before", "category", "include_updates", "dense_query"):
            self.assertEqual(first[name], second[name])
        step = result["steps"][0]
        self.assertEqual(step["attempts"], 1)
        self.assertEqual(step["replans"], [{"reason": "missing_target", "query": second["query"], "hits": 1}])
        metrics = workflow_summary(self.store)
        self.assertEqual((metrics["replans"], metrics["retries"]), (1, 0))

    async def test_interrupted_alternative_resumes_once_without_widening_or_repeating_first_subject(self):
        class Crash(BaseException):
            pass

        self.save("Orion notes", "模型上下文协议接入说明")
        job = self.jobs.create(ReportSpec(topic="Orion vs MCP", request_id="restart"))
        original = self.store.find

        def fail_alternative(**kwargs):
            if kwargs["query"] == alternate_query("MCP"):
                raise Crash()
            return original(**kwargs)

        with patch.object(self.store, "find", side_effect=fail_alternative), self.assertRaises(Crash):
            await self.jobs.run(job["id"])
        self.jobs.initialize()
        saved = self.jobs.get(job["id"])["steps"][1]["replans"]
        self.assertEqual(len(saved), 1)
        self.assertIsNone(saved[0]["hits"])
        with patch.object(self.store, "find", wraps=original) as find:
            result = await self.jobs.run(job["id"])
        find.assert_called_once()
        self.assertEqual(find.call_args.kwargs["query"], saved[0]["query"])
        self.assertEqual(result["status"], "review")
        self.assertTrue(result["steps"][0]["reused"])
        self.assertEqual(len(result["steps"][1]["replans"]), 1)

    async def test_alternative_must_still_match_original_version(self):
        self.save("Orion-R1 Agent")
        job = self.jobs.create(ReportSpec(topic="Orion-R9 Agent", request_id="version"))
        with patch.object(self.store, "find", wraps=self.store.find) as find, \
                patch.object(self.jobs.assistant, "run") as draft:
            first = await self.jobs.run(job["id"])
            second = await self.jobs.run(job["id"])
        self.assertEqual(find.call_count, 3)
        for result in (first, second):
            self.assertEqual(result["status"], "interrupted")
            self.assertEqual(result["sources"], [])
            self.assertEqual(len(result["steps"][0]["replans"]), 1)
            self.assertEqual(result["steps"][0]["replans"][0]["hits"], 0)
        draft.assert_not_called()
