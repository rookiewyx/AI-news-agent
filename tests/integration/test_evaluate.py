"""Exercise benchmark isolation and inference accounting without optional model dependencies."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app.agent.assistant import Question
from app.ingestion.catalog import Source, make_article
from app.retrieval.reranker import Reranker
from app.storage.store import Store
from eval.evaluate import collected, run, score


class EvaluationTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = Store(self.root / "corpus.db")
        docs = [make_article(Source("eval", "Fixture", "", "papers"), title, "Discuss RAG",
                             f"https://fixture.invalid/{i}", f"2026-01-0{i}")
                for i, title in enumerate(("RAG Alpha", "RAG Beta"), 1)]
        with self.store.connection() as db:
            self.store._save_articles(db, docs)
        self.comparisons = [(Question(question="RAG"), docs[0]["id"])]

    @patch("app.retrieval.reranker._load")
    def test_synthetic_default_and_disabled(self, load):
        baseline = run(rerank="off")
        self.assertNotIn("reranked", baseline)
        report = run()
        self.assertEqual(report["lexical"]["mrr_at_5"], baseline["lexical"]["mrr_at_5"])
        self.assertEqual(report["reranked"]["baseline"], "lexical")
        self.assertGreater(report["reranked"]["backends"]["light"], 0)
        self.assertEqual(report["guards"]["passed"], report["guards"]["cases"])
        load.assert_not_called()

    @patch("app.retrieval.reranker._load", side_effect=OSError("offline"))
    def test_auto_reports_fallback_but_explicit_cross_fails(self, load):
        (self.root / ".ready").touch()
        self.store.reranker = Reranker(self.root, "auto")
        report, _ = score(self.store, "lexical", self.comparisons)
        self.assertEqual(report["fallbacks"], {"model_unavailable": 1})
        self.assertEqual(report["backends"], {"light": 1})
        self.assertEqual(report["cross_pairs"], 0)
        self.store.reranker = Reranker(self.root, "cross")
        with self.assertRaisesRegex(RuntimeError, "model_unavailable"):
            score(self.store, "lexical", self.comparisons)
        with self.assertRaisesRegex(RuntimeError, "No cross-encoder inference"):
            score(self.store, "lexical", [(Question(question="unmatched"), "absent")])

    @patch("app.storage.store.Store.prepare_index")
    @patch("app.storage.store.Store._dense_rows", return_value=[])
    @patch("app.retrieval.reranker._load")
    def test_collected_reranks_only_final_stage_on_temporary_copy(self, load, dense, prepare):
        labels = self.root / "datasets"
        labels.mkdir()
        (labels / "collected.json").write_text(json.dumps([{"question": "RAG", "target": "RAG Alpha"}]))
        (labels / "cases.json").write_text(json.dumps({"refusals": ["unmatched"]}))
        before = self.store.path.read_bytes()
        load.return_value.rerank.return_value = [.1, .9]
        with patch("eval.evaluate.DATASETS", labels):
            report = collected(self.store.path, self.root, rerank="cross", rerank_dir=self.root)
        self.assertEqual(self.store.path.read_bytes(), before)
        self.assertEqual(report["queries"][0]["rank"],
                         {"lexical": 2, "shared_query": 2, "hybrid": 2, "reranked": 1})
        self.assertEqual(report["reranked"]["backends"], {"cross": 1})
        self.assertEqual(report["reranked"]["cross_pairs"], 2)
        self.assertGreaterEqual(report["reranked"]["latency_ms"]["p95"], 0)
        self.assertEqual(report["guards"], {"passed": 1, "cases": 1})
        load.assert_called_once_with(self.root)
        load.return_value.rerank.assert_called_once()
