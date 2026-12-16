"""Exercise the Agent evaluator on miniature fixtures, never the frozen workflow questions."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from eval import evaluate_agent_holdout as target


MICRO = {
    "version": "agent-micro",
    "as_of": "2012-03-18T12:00:00+08:00",
    "documents": [
        {"id": "a", "title": "QuartzWhale", "summary": "Version Coral15",
         "published": "2012-03-17T12:30:00+08:00"},
        {"id": "b", "title": "RusticBreeze", "summary": "Version Birch16",
         "published": "2012-03-17T10:35:00+08:00"},
        {"id": "c", "title": "QuartzWhale", "summary": "Version Maple17", "revises": "a",
         "published": "2012-03-17T12:30:00+08:00", "updated": "2012-03-18T11:40:00+08:00"},
    ],
    "cases": [
        {"id": "m1", "group": "idempotency", "topic": "QuartzWhale", "days": 2,
         "initial": ["a"], "expected": ["a"]},
        {"id": "m2", "group": "resume", "topic": "QuartzWhale vs RusticBreeze", "days": 2,
         "subjects": ["QuartzWhale", "RusticBreeze"], "initial": ["a"], "later": ["b"], "expected": ["a", "b"]},
        {"id": "m3", "group": "frozen", "topic": "QuartzWhale", "days": 2,
         "initial": ["a"], "later": ["c"], "expected": ["a"], "retain": "Coral15", "exclude": "Maple17"},
    ],
}


class AgentHoldoutTests(IsolatedAsyncioTestCase):
    async def test_validation_does_not_run_the_workflow(self):
        with patch.object(target, "_scenario", new_callable=AsyncMock) as scenario:
            manifest = await target.run(verify_only=True)
        scenario.assert_not_awaited()
        self.assertEqual((manifest["dataset"], manifest["documents"], manifest["cases"]),
                         ("agent-holdout-v1", 14, 14))
        with TemporaryDirectory() as folder:
            fixture = Path(folder) / "changed.json"
            fixture.write_bytes(b"{}")
            with patch.object(target, "DATASET", fixture), self.assertRaisesRegex(ValueError, "SHA-256"):
                await target.run(verify_only=True)

    @patch.object(target, "load_holdout", return_value=MICRO)
    async def test_real_engine_uses_temporary_clock_checkpoint_and_approval(self, load):
        report = await target.run()
        self.assertEqual(report["failures"], [])
        self.assertEqual(report["passed"], 3)
        self.assertEqual(report["groups"]["resume"], {"cases": 1, "passed": 1})

    @patch.object(target, "load_holdout", return_value=MICRO)
    async def test_failures_stay_in_the_denominator_and_do_not_abort_other_cases(self, load):
        with patch.object(target, "_scenario", new_callable=AsyncMock) as scenario:
            scenario.side_effect = [RuntimeError("fixture failure"), None, AssertionError("wrong state")]
            report = await target.run()
        self.assertEqual(scenario.await_count, 3)
        self.assertEqual((report["cases"], report["passed"]), (3, 1))
        self.assertEqual([r["id"] for r in report["failures"]], ["m1", "m3"])
        self.assertEqual(report["groups"]["idempotency"]["passed"], 0)

    async def test_source_violation_fails_even_if_the_job_completed(self):
        first = MICRO["cases"][0]
        wrong = {**MICRO, "cases": [{**first, "expected": ["b"]}]}
        with patch.object(target, "load_holdout", return_value=wrong):
            report = await target.run()
        self.assertEqual(report["passed"], 0)
        self.assertIn("wrong or duplicate evidence", report["failures"][0]["reason"])
