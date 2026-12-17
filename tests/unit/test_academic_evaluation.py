"""Offline checks for paid-run safeguards, paired results, and local accounting."""
import asyncio
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from app.agent.agent_runtime import Execution, ExecutionLimits
from app.agent.context_size import estimate
from app.agent.model_runtime import InvocationMeter, ModelResult, ModelRunError
from app.paths import RESULTS
from app.retrieval.evidence_guard import guard_rows
from eval.evaluate_academic import Budgeted, corpus, dataset, manifest, resume_run, retrieval, verify_report


class AcademicTests(unittest.TestCase):
    def test_paired_report_matches_pinned_sources_and_counts(self):
        cases = dataset()[0]["cases"]
        self.assertEqual(len(cases), 60)
        record = json.loads((RESULTS / "academic_v1.json").read_text(encoding="utf-8"))
        checked = verify_report(record, cases)
        self.assertEqual(checked["overall"]["agent"]["complete"], 44)
        self.assertEqual(checked["overall"]["rag"]["complete"], 50)
        record["results"][0]["id"] = 2
        with self.assertRaises(ValueError):
            verify_report(record, cases)

    def test_large_corpus_preserves_gold_ids_and_separates_challenges(self):
        urls = set()
        for group, length in (("dev", 60), ("blind", 24)):
            spec, sources = dataset(group)
            self.assertEqual(len(spec["cases"]), length)
            focus = {s["url"].rsplit("v", 1)[0] for s in sources}
            self.assertFalse(urls.intersection(focus))
            urls.update(focus)
            self.assertEqual(len(focus), 10)
            with TemporaryDirectory() as folder:
                store, lookup = corpus(Path(folder)/"large.db", dataset_id=group, large=True)
                self.assertEqual(len(lookup), 120)
                self.assertTrue(all(set(gold) <= set(range(1, 11)) for _, gold, _ in spec["cases"]))
                report = retrieval(spec["cases"][:1], store, lookup, False)
                self.assertEqual(set(report["summary"]), {"rag", "standard", "coverage"})

    def test_recheck_and_resume_preserve_budget_and_settings(self):
        path = RESULTS / "academic_dev_live_bm25.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        tasks = dataset()[0]["cases"]
        expected = manifest("dev", True)
        check = verify_report(record, tasks, expected)
        self.assertGreater(check["stages"]["tool_calls"], 0)
        provider = Budgeted(AsyncMock(), "unused")
        rows, failed = resume_run(path, tasks, record["settings"], expected, provider)
        self.assertEqual(rows, record["results"])
        self.assertEqual(provider.spent, round(record["spent_upper_cny"] * 1e6))
        self.assertEqual(failed, record["previous_failures"])
        with self.assertRaises(ValueError):
            resume_run(path, tasks, dict(record["settings"], tools=0), expected, provider)
        with self.assertRaises(ValueError):
            resume_run(path, tasks, record["settings"], manifest("blind", True), provider)
        record["results"][0]["agent"]["after_tools"] = [999]
        with self.assertRaises(ValueError):
            verify_report(record, tasks, expected)

    def test_calibration_cannot_override_missing_version(self):
        rows = [{"title": "Orion-1 performance", "summary": "accuracy"}]
        stats = {"page_distances": [0.01], "cross_scores": [9.]}
        self.assertEqual(guard_rows("Orion-2", rows, stats, min_logit=-5, max_distance=.54), [])

    @unittest.skipUnless(find_spec("tokenizers"), "optional local tokenizer")
    def test_token_count_ignores_training_truncation(self):
        from tokenizers import Tokenizer, models, pre_tokenizers
        tokenizer = Tokenizer(models.WordLevel({"hi": 0, "UNK": 1}, unk_token="UNK"))
        tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
        tokenizer.enable_truncation(max_length=1)
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "tokenizer.json")
            tokenizer.save(path)
            with patch.dict("os.environ", RADAR_TOKENIZER_PATH=path):
                self.assertEqual(estimate("hi hi hi hi hi"), 5)


class BudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_unaffordable_judge_request_never_sent(self):
        provider = Budgeted(AsyncMock(), "unused")
        provider.cap = 100
        with self.assertRaises(RuntimeError):
            await provider._request({"max_tokens": 100}, InvocationMeter(), None)
        provider.client.stream.assert_not_called()
        self.assertEqual((provider.pending, provider.spent), (0, 0))

    async def test_parallel_reservation_released_on_cancellation(self):
        started = asyncio.Event()
        execution = Execution(ExecutionLimits(tokens=180), report=True)

        async def block(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        provider = AsyncMock()
        provider.run.side_effect = block
        async def worker():
            return await execution.invoke(provider, "research_worker", "select", {}, max_tokens=120)
        task = asyncio.create_task(worker())
        await asyncio.wait_for(started.wait(), 2)
        with self.assertRaises(ModelRunError):
            await worker()
        provider.run.assert_awaited_once()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(execution.reserved_tokens, 0)
        provider.run.side_effect = None
        provider.run.return_value = ModelResult("{}", [], [], 1, 10)
        await worker()
        self.assertEqual(execution.tokens, 10)
        self.assertEqual(len(execution.calls), 2)
