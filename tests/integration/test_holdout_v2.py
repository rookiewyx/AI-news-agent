"""Offline integrity checks for the frozen bilingual holdout. Never run retrieval."""
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app.improvement import evaluate_holdout as evaluator


class HoldoutV2Tests(unittest.TestCase):
    def test_verify_only_uses_v2_and_skips_retrieval(self):
        with patch.object(evaluator, "_corpus", side_effect=AssertionError("unexpected indexing")):
            report = evaluator.run(dataset="v2", verify_only=True)
        self.assertEqual(report["dataset"], "holdout-v2")
        self.assertEqual(report["sha256"], evaluator.SHA256_V2)
        self.assertNotEqual(report["sha256"], evaluator.SHA256)
        self.assertEqual((report["documents"], report["cases"]), (30, 64))
        self.assertNotIn("results", report)

    def test_version_allowlist_and_fingerprint(self):
        with self.assertRaisesRegex(ValueError, "Unknown holdout"):
            evaluator.load_holdout("../other")
        with TemporaryDirectory() as folder:
            copy = Path(folder) / "holdout.json"
            raw = evaluator.DATASET_V2.read_bytes().replace(b"\r\n", b"\n")
            with patch.object(evaluator, "DATASET_V2", copy):
                copy.write_bytes(raw.replace(b"\n", b"\r\n"))
                self.assertEqual(evaluator.load_holdout("v2")["version"], "holdout-v2")
                copy.write_bytes(raw + b" ")
                with self.assertRaisesRegex(ValueError, "holdout-v2 SHA-256 mismatch"):
                    evaluator.load_holdout("v2")

    def test_positive_coverage_and_negative_groups(self):
        data = evaluator.load_holdout("v2")
        docs, cases = data["documents"], data["cases"]
        self.assertEqual(len({q["question"] for q in cases}), 64)
        self.assertEqual({doc["id"] for doc in docs}, {i for q in cases for i in q["expected"]})
        self.assertEqual(Counter(q["group"] for q in cases if not q["expected"]), {
            "no_evidence_domain": 6, "no_evidence_entity": 6,
            "no_evidence_version": 6, "no_evidence_scope": 6,
        })
        self.assertEqual(Counter(q["group"] for q in cases if q["expected"]), {
            "version": 8, "cross_language": 8, "compare": 6,
            "scope": 6, "followup": 6, "semantic": 6,
        })
        for case in cases:
            self.assertEqual(bool(case.get("previous")), case["group"] == "followup")
            self.assertEqual(len(case["expected"]) > 1, case["group"] == "compare")

    def test_explicit_scopes_match_metadata(self):
        data = evaluator.load_holdout("v2")
        now = datetime.fromisoformat(data["as_of"])
        today = now.date()
        monday = today - timedelta(days=today.weekday())
        docs = data["documents"]
        published = {d["id"]: datetime.fromisoformat(d["published"]) for d in docs}
        self.assertTrue(all(t <= now for t in published.values()))
        scopes = [
            {d["id"] for d in docs if d["saved"]},
            {i for i, t in published.items() if t.date() == today},
            {i for i, t in published.items() if t.date() == today - timedelta(days=1)},
            {i for i, t in published.items() if monday <= t.date() <= today},
            {i for i, t in published.items() if monday - timedelta(days=7) <= t.date() < monday},
            {d["id"] for d in docs if d["category"] == "papers"},
        ]
        # Each scope has both a supported query and a near miss.
        scoped = {q["id"]: set(q["allowed"]) for q in data["cases"] if "allowed" in q}
        for start in (23, 59):
            for offset, allowed in enumerate(scopes):
                self.assertEqual(scoped.pop(f"q{start + offset}"), allowed)
        self.assertFalse(scoped)


if __name__ == "__main__":
    unittest.main()
