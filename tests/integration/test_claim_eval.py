"""Canary failures for the versioned citation replay."""
from unittest import TestCase
from unittest.mock import patch

from eval import evaluate_claims


class ClaimEvaluationTests(TestCase):
    def test_fixed_excerpts_and_rejections(self):
        report = evaluate_claims.evaluate()
        self.assertTrue(report["passed"], report["misses"])
        self.assertEqual(report["papers"], 10)
        expected = dict(inventory=2, binding=10, supported=10, minimal=10, rejected=29,
                        snapshot=6, renumbered=10)
        self.assertEqual(report["scores"], {k: {"total": n, "hits": n} for k, n in expected.items()})

    def test_independent_labels_catch_a_wrong_link_and_a_false_acceptance(self):
        analyze = evaluate_claims.paper_comparison.analyze
        supports = evaluate_claims.claim_evidence.supports

        def wrong_link(store, ids):
            rows, comparison = analyze(store, ids)
            for item in comparison["claims"]:
                if item["dataset"] == "HumanEval":
                    item["url"] = "https://arxiv.org/abs/2303.11366v1"
            return rows, comparison

        def accepts_baseline(comparison, candidate):
            return candidate.get("value") == "4" or supports(comparison, candidate)

        with patch.object(evaluate_claims.paper_comparison, "analyze", wrong_link), \
                patch.object(evaluate_claims.claim_evidence, "supports", accepts_baseline):
            report = evaluate_claims.evaluate()
        self.assertFalse(report["passed"])
        self.assertEqual(report["misses"]["M01"], ["rejected"])
        self.assertCountEqual(report["misses"]["R05"], ["binding", "supported", "renumbered"])
        self.assertEqual(report["scores"]["rejected"], {"hits": 28, "total": 29})

    def test_changed_task_fingerprint_blocks_evaluation(self):
        with patch.object(evaluate_claims, "FINGERPRINT", "mismatch"):
            with self.assertRaisesRegex(ValueError, "fingerprint"):
                evaluate_claims.evaluate()
