"""Validate the holdout protocol on tiny substitutes. Never grade the real cases here."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from app.improvement import evaluate_holdout as target


SAMPLE = {
    "version": "micro",
    "as_of": "2010-06-12T12:00:00+08:00",
    "documents": [
        {"id": "a", "category": "models", "published": "2010-06-12T00:00:00+08:00",
         "title": "UmbraAxis East", "summary": "Small batch", "saved": True},
        {"id": "b", "category": "models", "published": "2010-06-11T23:59:59+08:00",
         "title": "UmbraAxis West", "summary": "Large batch"},
    ],
    "cases": [
        {"id": "1", "group": "scope", "question": "昨天的 UmbraAxis 模型发布",
         "expected": ["b"], "allowed": ["b"]},
        {"id": "2", "group": "scope", "question": "我收藏的 UmbraAxis",
         "expected": ["a"], "allowed": ["a"]},
        {"id": "3", "group": "compare", "question": "UmbraAxis", "expected": ["a", "b"]},
        {"id": "4", "group": "empty", "question": "Nebulosa", "expected": []},
    ],
}


class HoldoutTests(TestCase):
    def test_real_fixture_is_frozen_without_running_it(self):
        with patch.object(target, "_score") as score:
            summary = target.run(verify_only=True)
        score.assert_not_called()
        self.assertEqual((summary["dataset"], summary["documents"], summary["cases"]),
                         ("holdout-v1", 24, 50))

    def test_hash_accepts_crlf_but_rejects_edits(self):
        raw = b'{"documents":[],"cases":[]}\n'
        with TemporaryDirectory() as folder:
            file = Path(folder) / "micro.json"
            with patch.object(target, "DATASET", file), patch.object(target, "SHA256", sha256(raw).hexdigest()):
                file.write_bytes(raw.replace(b"\n", b"\r\n"))
                self.assertEqual(target.load_holdout()["cases"], [])
                file.write_bytes(raw + b" ")
                with self.assertRaisesRegex(ValueError, "SHA-256"):
                    target.load_holdout()

    def test_partial_coverage_misses_scope_and_empty_targets_are_distinct(self):
        cases = SAMPLE["cases"]
        rows = [["a", "b"], [], ["a", "a", "x", "y", "z", "b"], ["b"]]
        metrics = target.summarize(cases, rows, details=True)
        self.assertEqual(metrics["positive_cases"], 3)
        self.assertEqual(metrics["hit_at_1"], 1 / 3)
        self.assertEqual(metrics["mrr_at_5"], .5)
        self.assertEqual(metrics["recall_at_5"], .5)
        self.assertEqual(metrics["all_at_5"], 1 / 3)
        self.assertEqual(metrics["scope"], {"passed": 1, "cases": 2})
        self.assertEqual(metrics["no_evidence"], {"passed": 0, "cases": 1})
        self.assertEqual(metrics["complete"]["passed"], 0)
        self.assertEqual(metrics["details"][0]["outside"], ["a"])
        self.assertEqual(metrics["details"][2]["missing"], ["b"])

    @patch.object(target, "load_holdout", return_value=SAMPLE)
    def test_temporary_corpus_uses_frozen_dates_and_bookmarks(self, load):
        with patch.object(target, "VectorIndex") as vector:
            report = target.run(rerank="light")
        vector.assert_not_called()
        self.assertEqual(list(report["results"]), ["lexical", "lexical_light"])
        for scores in report["results"].values():
            self.assertEqual(scores["complete"], {"passed": 4, "cases": 4})
            self.assertNotIn("details", scores)
        self.assertGreater(report["results"]["lexical_light"]["backends"]["light"], 0)

    @patch.object(target, "load_holdout", return_value=SAMPLE)
    def test_ablation_reuses_the_same_ranked_page(self, load):
        with patch.object(target.Store, "find", autospec=True, side_effect=target.Store.find) as find:
            scores = target.run(compare_guard=True)["results"]["lexical"]
        self.assertEqual(find.call_count, len(SAMPLE["cases"]))
        self.assertEqual(scores["guarded"]["complete"], scores["complete"])
        self.assertEqual(scores["guarded"]["lost_positive_cases"], 0)
        self.assertEqual(sum(scores["guarded"]["decisions"].values()), 4)

    def test_no_demo_rows_and_cannot_open_an_existing_database(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "probe.db"
            store, ids = target._corpus(path, SAMPLE["documents"], None)
            with store.connection() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM articles").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT count(*) FROM article_search").fetchone()[0], 2)
            self.assertEqual(set(ids.values()), {"a", "b"})
            with self.assertRaises(FileExistsError):
                target._corpus(path, SAMPLE["documents"], None)

    @patch.object(target, "plan_query")
    def test_requested_models_cannot_silently_fall_back(self, plan):
        def fail(**stats):
            def search(store, *, diagnostics, **kwargs):
                diagnostics.update(stats)
                return []
            return search

        for mode, reason, stats in (
            ("off", "Hybrid holdout", {"fallback": "index_warming"}),
            ("cross", "Reranking fell back", {"rerank_fallback": "model_busy"}),
            ("cross", "No cross", {"reranker": "off"}),
        ):
            plan.return_value.search.side_effect = fail(**stats)
            with self.assertRaisesRegex(RuntimeError, reason):
                target._score(None, {}, SAMPLE, hybrid=True, mode=mode, details=False)
