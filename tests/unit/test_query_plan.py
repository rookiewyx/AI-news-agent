"""Policy and metric checks independent of embeddings, wall clock and API credentials."""
from datetime import datetime
from unittest import TestCase
from unittest.mock import Mock

from app.agent.assistant import Question
from app.ingestion.catalog import SHANGHAI
from app.retrieval.query_plan import plan_query
from eval.evaluate import metrics, search


class QueryPlanTests(TestCase):
    def test_same_keywords_do_not_discard_the_semantic_difference(self):
        first, second = [plan_query(Question(question=text), False) for text in
                         ("哪篇论文评测了智能体做分子模拟的能力？", "用昇腾芯片做基础设施开发的编程智能体评测")]
        self.assertEqual(first.lexical, second.lexical)
        self.assertIn("分子模拟", first.semantic)
        self.assertIn("昇腾芯片", second.semantic)
        self.assertEqual(first.scope.category, "papers")

    def test_calendar_previous_week_and_current_day_override(self):
        now = datetime(2026, 12, 14, 0, 0, tzinfo=SHANGHAI)
        previous = plan_query(Question(question="上周有哪些新论文？"), False, now=now)
        self.assertEqual((previous.lexical, previous.semantic), ("", ""))
        self.assertEqual((previous.scope.after, previous.scope.before),
                         ("2026-12-06T16:00:00+00:00", "2026-12-13T16:00:00+00:00"))
        followup = Question(question="那今天呢？", history=[{"role": "user", "content": "上周收藏的论文"}])
        plan = plan_query(followup, False, now=now, rewritten="过去 60 天所有资讯")
        self.assertEqual(plan.scope.after, previous.scope.before)
        self.assertTrue(plan.scope.saved)
        self.assertEqual(plan.scope.category, "papers")

    def test_mrr_counts_misses_as_zero_and_hybrid_fallback_fails(self):
        values = metrics([1, 2, None])
        self.assertEqual(values["mrr_at_5"], .5)
        self.assertEqual(values["hit_at_1"], 1/3)
        store = Mock()
        store.find.side_effect = lambda **opts: opts["diagnostics"].update(fallback="index_warming")
        with self.assertRaisesRegex(RuntimeError, "index_warming"):
            search(store, Question(question="RAG"), "hybrid")
