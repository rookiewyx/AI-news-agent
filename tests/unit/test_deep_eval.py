"""Regression guard for the offline synthetic evidence audit."""
from unittest import TestCase
from unittest.mock import patch

from eval import evaluate_deep


class DeepEvaluationTests(TestCase):
    def test_frozen_scenarios(self):
        report = evaluate_deep.evaluate()
        self.assertTrue(report["passed"], report["misses"])
        self.assertEqual(report["cases"], 25)
        self.assertEqual(report["scores"]["parsed_tables"]["total"], 18)
        self.assertEqual(report["scores"]["positive_tables"]["total"], 5)
        self.assertEqual(report["scores"]["no_false_alert"]["total"], 20)

    def test_wrong_row_and_false_sufficiency_fail_the_gate(self):
        audit = evaluate_deep.audit

        def corrupted(comparison):
            output = audit(comparison)
            if output["conflicts"]:
                output["conflicts"][0]["values"][0]["ordinal"] += 1
            output.update(gaps=[], level="strong")
            return output

        with patch.object(evaluate_deep, "audit", corrupted):
            report = evaluate_deep.evaluate()
        self.assertFalse(report["passed"])
        self.assertEqual(report["scores"]["positive_tables"]["hits"], 0)
        self.assertCountEqual(report["misses"]["gains-and-targets"], ["gaps", "level"])

    def test_dropping_all_rows_cannot_pass_negative_controls(self):
        with patch.object(evaluate_deep, "experiments", return_value=[]):
            report = evaluate_deep.evaluate()
        self.assertFalse(report["passed"])
        self.assertIn("parsed_tables", report["misses"]["different-cutoffs"])
