"""Verify the real-excerpt replay detects mismatched evidence and stale updates."""
from unittest import TestCase
from unittest.mock import patch

from eval import evaluate_research


class ResearchEvaluationTests(TestCase):
    def test_frozen_excerpts_through_local_jobs(self):
        report = evaluate_research.evaluate()
        self.assertTrue(report["passed"], report["misses"])
        self.assertEqual((report["papers"], report["jobs"]), (10, 8))
        totals = {"no_model": 8, "approval_gate": 8, "selection": 5, "coverage": 5, "binding": 10,
                  "approved_export": 5, "abstained": 3, "version_delta": 1, "frozen_export": 1,
                  "watch_update": 1, "watch_idempotency": 1}
        self.assertEqual({key: counts["total"] for key, counts in report["scores"].items()}, totals)

    def test_wrong_source_and_missing_delta_fail_the_gate(self):
        run = evaluate_research.ResearchJobs.run
        compare = evaluate_research.report_diff.compare

        async def wrong_origin(jobs, key):
            job = await run(jobs, key)
            if job["topic"] == "GSM8K":
                a, b = job["comparison"]["papers"]
                a["results"][0]["url"] = b["results"][0]["url"]
            return job

        def stale_delta(before, after):
            return compare(before, after) | {"resolved": []}

        with patch.object(evaluate_research.ResearchJobs, "run", wrong_origin), \
                patch.object(evaluate_research.report_diff, "compare", stale_delta):
            report = evaluate_research.evaluate()
        self.assertFalse(report["passed"])
        self.assertEqual(report["scores"]["binding"], {"hits": 9, "total": 10})
        self.assertIn("version_delta", report["misses"]["accuracy-after"])
        self.assertIn("watch_update", report["misses"]["accuracy-watch"])
