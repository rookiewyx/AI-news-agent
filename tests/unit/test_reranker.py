"""Deterministic ranking and failure tests without a model download or optional dependencies."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from app.retrieval.reranker import CROSS_CHARS, CROSS_LIMIT, MODEL, Reranker


def article(key, title, summary=""):
    return {"id": key, "title": title, "summary": summary}


class RankingTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = Path(folder.name)
        self.rows = [article(1, "DeepSeek-R10", "实验对比"), article(2, "DeepSeek-R1", "实验对比")]

    @patch("app.retrieval.reranker._load")
    def test_default_model_free_ranking_preserves_version_identifier(self, load):
        stats = {}
        rows = Reranker(self.cache).rerank("DeepSeek-R1 的实验对比", self.rows, lexical=self.rows,
                                           dense=[{"id": 1, "distance": .1}], diagnostics=stats)
        self.assertEqual(rows, self.rows[::-1])
        self.assertEqual(stats["reranker"], "light")
        self.assertTrue(stats["rerank_changed"])
        self.assertEqual(stats["rerank_count"], 2)
        self.assertGreaterEqual(stats["rerank_ms"], 0)
        self.assertNotIn("DeepSeek", str(stats))
        load.assert_not_called()

    def test_title_body_and_passage_coverage_with_stable_ties(self):
        one = article(1, "论模型推理")
        two = article(2, "论模型推理", "检索增强")
        three = article(3, "论模型推理") | {"passage": {"section": "方法", "text": "检索增强"}}
        four = article(4, "检索增强")
        rows = Reranker(mode="light").rerank("检索增强", [one, two, three, four])
        self.assertEqual(rows, [four, two, three, one])
        self.assertIs(rows[2], three)
        self.assertEqual(one, article(1, "论模型推理"))

    def test_semantic_signal_rescues_cross_language_candidates(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""SELECT 1 id, 'Unrelated' title, '' summary, .70 distance
                                 UNION ALL SELECT 2, 'Multilingual techniques', '', .23""").fetchall()
        result = Reranker(mode="light").rerank("多语言检索", rows, dense=rows[::-1])
        self.assertEqual(result[0]["id"], 2)

    @patch("app.retrieval.reranker._load")
    def test_browse_disabled_and_single_results_skip_inference(self, load):
        self.assertEqual(Reranker(mode="cross").rerank(" ", self.rows), self.rows)
        self.assertEqual(Reranker(mode="cross").rerank("text", self.rows[:1]), self.rows[:1])
        self.assertEqual(Reranker(mode="off").rerank("DeepSeek-R1", self.rows), self.rows)
        with self.assertRaises(ValueError):
            Reranker(mode="invalid")
        load.assert_not_called()

    def test_explicit_prepare_then_offline_inference_only(self):
        engine = Mock()
        engine.rerank.return_value = [.2, .9]
        factory = Mock(return_value=engine)
        module = SimpleNamespace(TextCrossEncoder=factory)
        with patch.dict("sys.modules", {"fastembed.rerank.cross_encoder": module}):
            Reranker(self.cache).prepare()
            self.assertEqual((self.cache / ".ready").read_text(encoding="utf-8"), MODEL)
            stats = {}
            result = Reranker(self.cache).rerank("compare", self.rows, diagnostics=stats)
        self.assertEqual(result, self.rows[::-1])
        self.assertEqual([c.kwargs["local_files_only"] for c in factory.call_args_list], [False, True])
        self.assertEqual(stats["reranker"], "cross")
        self.assertEqual(stats["cross_count"], 2)

    @patch("app.retrieval.reranker._load")
    def test_cross_candidate_budget_and_tail_integrity(self, load):
        rows = [article(i, "Paper", "body " * 200) for i in range(CROSS_LIMIT + 5)]
        rows[0]["passage"] = {"text": "Full text", "section": "Discussion"}
        rows[1].update(title="A" * 350, passage={"section": "B" * 210, "text": "Body visible"})
        load.return_value.rerank.return_value = range(CROSS_LIMIT)
        result = Reranker(self.cache, "cross").rerank("question", rows)
        self.assertEqual(result, rows[:CROSS_LIMIT][::-1] + rows[CROSS_LIMIT:])
        docs = load.return_value.rerank.call_args.args[1]
        self.assertEqual(len(docs), CROSS_LIMIT)
        self.assertIn("Discussion Full text", docs[0])
        self.assertIn("Body visible", docs[1])
        self.assertTrue(all(len(doc) <= CROSS_CHARS for doc in docs))

    @patch("app.retrieval.reranker._load")
    def test_busy_broken_or_invalid_cross_encoder_keeps_all_light_results(self, load):
        engine = Reranker(self.cache, "cross")
        stats = {}
        with engine._lock:
            rows = engine.rerank("DeepSeek-R1", self.rows, diagnostics=stats)
        self.assertEqual(rows, self.rows[::-1])
        self.assertEqual(stats["rerank_fallback"], "model_busy")
        load.assert_not_called()
        load.return_value.rerank.side_effect = [RuntimeError("model failed"), [.1], [float("nan"), .2]]
        for _ in range(3):
            rows = engine.rerank("DeepSeek-R1", self.rows, diagnostics=stats)
            self.assertEqual(rows, self.rows[::-1])
            self.assertEqual(stats["reranker"], "light")
            self.assertEqual(stats["rerank_fallback"], "model_unavailable")
