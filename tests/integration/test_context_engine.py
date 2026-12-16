"""Regression checks of the same context boundary used by chat and saved reports."""
from copy import deepcopy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from pydantic import ValidationError

from app.agent.agent_runtime import Execution, ExecutionLimits, RunRecord
from app.agent.assistant import Assistant, HistoryItem, Question, ReportSession, clean_history
from app.agent.context_engine import pack
from app.agent.context_size import compact_json, estimate
from app.agent.harness_runtime import HarnessResult, HarnessRunError
from app.storage.store import Store
from app.tools.research_tools import RetrievalScope
from app.workflow.research_jobs import ReportSpec, ResearchJobs


def example():
    return {
        "recent_dialogue": [{"role": "user", "content": "后续都用简体中文。"},
                            {"role": "assistant", "content": "上次收集的信息。" * 200}],
        "personal_context": [{"title": "偏好", "content": "优先报告延迟"}],
        "request": {"question": "这些结果如何？", "local_evidence": [
            {"number": 4, "title": "日志", "summary": "延迟没有下降",
             "passage": {"text": 'A 比 B 慢 0.76 ms。\n检测到 "OOM"。', "locator": "p. 8"}}]},
        "profile": {"mode": "research", "date": "2025-06-13"},
    }


def fixture(*answers):
    results = [HarnessResult(answer, [], [], 1, 8) for answer in answers]
    return SimpleNamespace(configuration_error="", model="fixture", run=AsyncMock(side_effect=results))


class PackingTests(unittest.TestCase):
    def test_unit_convention_and_settings(self):
        self.assertEqual([estimate(s) for s in ["", "abcd", "abcde", "ab档案🧪"]], [0, 1, 2, 4])
        with patch.dict(os.environ, RADAR_BUDGET_CONTEXT_TOKENS="1500"):
            self.assertEqual(ExecutionLimits.from_env().context_tokens, 1500)
        with self.assertRaises(ValidationError):
            ExecutionLimits(context_tokens=0)

    def test_exact_fit_drops_only_optional_data_and_never_mutates_sources(self):
        payload = example()
        original = deepcopy(payload)
        minimal = compact_json({"recent_dialogue": [], "request": payload["request"], "profile": payload["profile"]})
        limit = estimate("规则") + estimate(minimal)
        result = pack("draft", "规则", payload, limit)
        self.assertEqual((result.text, result.usage.after), (minimal, limit))
        self.assertEqual((result.usage.history_after, result.usage.memory_after, result.usage.evidence_after), (0, 0, 1))
        blocked = pack("draft", "规则", payload, limit - 1)
        self.assertTrue(blocked.usage.blocked)
        self.assertEqual((blocked.text, blocked.usage.after, blocked.usage.evidence_after), ("", 0, 0))
        self.assertEqual(payload, original)

    def test_chronological_constraints_and_new_topic(self):
        payload = example()
        payload["recent_dialogue"].extend([
            {"role": "user", "content": "无关消息" + str(i)} for i in range(8)])
        payload["recent_dialogue"].append({"role": "user", "content": "分析 Pegasus-R3 运行时间。"})
        payload["request"]["question"] = "这些结果如何？"
        result = pack("draft", "规则", payload, 800)
        data = json.loads(result.text)
        self.assertEqual(data["recent_dialogue"][0], payload["recent_dialogue"][0])
        self.assertEqual(data["recent_dialogue"][-1], payload["recent_dialogue"][-1])
        self.assertLess(result.usage.after, result.usage.before)
        self.assertEqual(data["personal_context"], payload["personal_context"])
        self.assertEqual(data["request"], payload["request"])
        payload["request"]["question"] = "换个话题，今天有什么论文？"
        self.assertEqual(pack("draft", "规则", payload, 800).usage.history_after, 0)

    def test_history_window_and_rewrite_do_not_inherit_old_citations(self):
        history = [HistoryItem(role="user", content="比较 Pelican 和 Crane [3]"),
                   HistoryItem(role="assistant", content="结果［8］\n 证据 ［8］ 旧引文\n证据 [3] 另一份旧引文")]
        cleaned = clean_history(history)
        rewrite = pack("radar_query", "", {"question": "它们呢？", "history": cleaned}, 100)
        self.assertEqual(json.loads(rewrite.text)["history"], [{"role": "user", "content": "比较 Pelican 和 Crane"},
                                                              {"role": "assistant", "content": "结果"}])
        Question(question="继续", history=history * 12)
        with self.assertRaises(ValidationError):
            Question(question="继续", history=history * 12 + history[:1])

    def test_non_dialogue_operations_are_all_or_nothing(self):
        source = example()["request"]["local_evidence"]
        for operation, body in [("radar_verdict", {"claims": ["不存在提升"], "sources": source}),
                                ("radar_repair", {"accepted_claims": ["已核实"], "evidence": source}),
                                ("report_plan", {"topic": "研究论文"})]:
            with self.subTest(operation=operation):
                raw = json.dumps(body, ensure_ascii=False)
                size = estimate("system") + estimate(compact_json(body))
                packed = pack(operation, "system", raw, size)
                self.assertEqual(json.loads(packed.text), body)
                self.assertEqual(packed.usage.evidence_after, int(operation != "report_plan"))
                self.assertTrue(pack(operation, "system", raw, size - 1).usage.blocked)


class ContextExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "radar.sqlite3")

    async def test_oversized_input_reserves_nothing_and_never_leaks_content_to_logs(self):
        harness = fixture()
        execution = Execution(ExecutionLimits(context_tokens=4))
        execution.reserve = AsyncMock()
        with self.assertRaisesRegex(HarnessRunError, "上下文"):
            await execution.invoke(harness, "draft", "规则", example())
        execution.reserve.assert_not_awaited()
        harness.run.assert_not_awaited()
        record = execution.record("fallback")
        self.assertEqual((record.blocked, record.model_calls, record.tokens), ("context", 0, 0))
        self.assertNotIn("OOM", record.model_dump_json())
        self.assertTrue(record.context[0].blocked)
        old = record.model_dump(exclude={"context": True, "limits": {"context_tokens"}})
        self.assertEqual(RunRecord.model_validate(old).context, [])

    async def test_blocked_chat_still_has_local_results(self):
        harness = fixture()
        assistant = Assistant(self.store, harness, limits=ExecutionLimits(context_tokens=20))
        result = await assistant.run(Question(question="DeepSeek 论文"))
        self.assertEqual(result["mode"], "本地检索")
        self.assertTrue(result["evidence"])
        self.assertEqual(result["execution"]["blocked"], "context")
        harness.run.assert_not_awaited()

    async def test_single_input_limit_independent_of_call_usage_and_tools(self):
        harness = fixture("可用")
        execution = Execution(ExecutionLimits(context_tokens=700))
        await execution.invoke(harness, "draft", "规则", example(), database=self.store.path,
                               scope=RetrievalScope())
        call = harness.run.await_args
        used = estimate(call.args[0]) + estimate(call.args[1])
        self.assertEqual(used + call.kwargs["context_remaining"], 700)
        self.assertEqual(used, execution.context[0].after)
        self.assertEqual(execution.tokens, 8)

    async def test_report_can_resume_from_frozen_sources_after_context_block(self):
        draft = {"claims": [{"text": "模型支持不同推理模式。", "references": [
            {"number": 1, "quote": "统一快速回答和深度推理"}]}]}
        harness = fixture(json.dumps(draft), '{"supported":[true]}')
        small = ResearchJobs(self.store, Assistant(self.store, harness, limits=ExecutionLimits(context_tokens=32)))
        small.initialize()
        key = small.create(ReportSpec(topic="GPT-5", request_id="context-recovery"))["id"]
        interrupted = await small.run(key)
        self.assertEqual(interrupted["status"], "interrupted")
        self.assertEqual(interrupted["execution"]["blocked"], "context")
        self.assertEqual(interrupted["execution"]["model_calls"], 0)
        harness.run.assert_not_awaited()
        jobs = ResearchJobs(self.store, Assistant(self.store, harness))
        jobs.initialize()
        with patch.object(self.store, "find", side_effect=AssertionError("repeated retrieval")):
            ready = await jobs.run(key)
        self.assertEqual(ready["status"], "review")
        self.assertEqual(ready["execution"]["model_calls"], 2)
        self.assertEqual([r["operation"] for r in ready["execution"]["context"]], ["draft", "radar_verdict"])

    async def test_stable_instructions_and_local_match_can_differ_from_sent_notes(self):
        harness = fixture("一", "二")
        memory = MagicMock()
        memory.context.return_value = [{"title": "本地匹配", "content": "隐私" * 190}]
        assistant = Assistant(self.store, harness, memory=memory, limits=ExecutionLimits(context_tokens=560, tools=0))
        with patch.object(self.store, "preferences", side_effect=[{"topics": ["alpha"]}, {"topics": ["beta"]}]):
            for topic in ("alpha", "beta"):
                result = await assistant.run(Question(question="学习计划", mode="general"))
                self.assertEqual(result["personal_context"], memory.context.return_value)
                usage = result["execution"]["context"][0]
                self.assertEqual((usage["memory_before"], usage["memory_after"]), (1, 0))
                system, text = harness.run.await_args.args
                self.assertNotIn(topic, system)
                self.assertEqual(json.loads(text)["profile"]["topics"], [topic])
                self.assertNotIn("personal_context", text)
        self.assertEqual(harness.run.await_args_list[0].args[0], harness.run.await_args_list[1].args[0])
        self.assertNotIn("隐私", json.dumps(self.store.runs(), ensure_ascii=False))

    async def test_frozen_generation_uses_snapshot_date_and_ignores_live_preferences(self):
        harness = fixture('{"claims":[]}', '{"claims":[]}')
        memory = MagicMock()
        assistant = Assistant(self.store, harness, memory=memory)
        session = ReportSession(None, AsyncMock(), Execution(ExecutionLimits(), report=True), "2025-04-08")
        question = Question(question="它有哪些研究进展", history=[HistoryItem(role="user", content="private")])
        snapshot = self.store.find(query="DeepSeek", demo=True, limit=1, hybrid=False)
        self.assertTrue(snapshot)
        with patch.object(self.store, "preferences", side_effect=AssertionError("read live settings")):
            await assistant.run(question, snapshot=snapshot, session=session)
        first = harness.run.await_args_list[0]
        body = json.loads(first.args[1])
        self.assertEqual((body["profile"]["date"], body["profile"]["topics"]), (session.as_of, []))
        self.assertNotIn("private", first.args[1])
        self.assertNotIn("personal_context", body)
        self.assertNotIn("database", first.kwargs)
        memory.context.assert_not_called()
