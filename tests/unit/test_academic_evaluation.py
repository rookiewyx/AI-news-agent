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

    def test_paragraph_challenge_preserves_real_versions_and_gold_ordinals(self):
        spec, sources = dataset("v2")
        self.assertEqual(len(spec["cases"]), 30)
        with TemporaryDirectory() as tmp:
            store, lookup = corpus(Path(tmp)/"challenge.db", dataset_id="v2", large=True)
            self.assertEqual(len(lookup), 111)
            with store.connection() as db:
                keys = {(lookup[u], ordinal) for u, ordinal in db.execute(
                    "SELECT a.url,p.ordinal FROM paper_passages p JOIN articles a ON a.id=p.article_id "
                    "JOIN paper_documents d ON a.id=d.article_id AND a.revision=d.revision")}
            self.assertEqual(len(keys), 25)
            for (_, gold, _), targets in zip(spec["cases"], spec["gold_passages"], strict=True):
                self.assertEqual([key[0] for key in targets], gold)
                self.assertTrue(all(tuple(key) in keys for key in targets))

    def test_judge_sees_cited_distractors_from_both_arms_and_counts_disjoint_errors(self):
        from eval.evaluate_academic import Grade, grade_counts, referenced_claims
        sources = {"1": {"title": "focus"}}
        items = [{"text": "fact", "references": [{"number": 1, "quote": "excerpt"}]}]
        for n in (2, 3):
            record = dict(url=str(n), number=1, title="paper", summary="excerpt")
            claims = referenced_claims(items, [record], {str(n): n}, sources, 1)
            self.assertEqual(claims[0]["references"][0]["source"], str(n))
            self.assertEqual(sources[str(n)]["role"], "非目标干扰文")
        self.assertEqual(set(sources), {"1", "2", "3"})
        grade = Grade(labels=["hallucination", "distractor_drift", "supported"], complete=True)
        counts = grade_counts(grade, 3, True)
        self.assertEqual(counts, dict(hallucination=1, distractor_drift=1, unsupported=2, complete=False))
        with self.assertRaises(ValueError):
            grade_counts(grade, 2, True)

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

    def test_regression_rejects_mismatched_sources_and_recomputes_recall(self):
        from eval.evaluate_academic import verify_retrieval
        report = json.loads((RESULTS / "academic_blind_v1_regression_r24.json").read_text(encoding="utf-8"))
        cases = dataset("blind")[0]["cases"]
        stats = verify_retrieval(report, cases, manifest("blind", True))
        self.assertEqual(stats["coverage"]["positives"], 20)
        report["results"][0]["coverage"] = [121]
        with self.assertRaises(ValueError):
            verify_retrieval(report, cases, manifest("blind", True))

    def test_diagnostic_consistency_and_no_text_in_live_report(self):
        report = json.loads((RESULTS / "academic_dev_hybrid_r24.json").read_text(encoding="utf-8"))
        cases = dataset("dev")[0]["cases"]
        expected = manifest("dev", True)
        verify_report(report, cases, expected)
        for row in report["results"]:
            for arm in ("rag", "agent"):
                self.assertFalse({"text", "quote", "question", "sources", "prompt", "answer"} & row[arm].keys())
        agent = report["results"][0]["agent"]
        for key in ("raw_claims", "verified_claims", "hallucination"):
            prior, agent[key] = agent[key], -1
            with self.assertRaises(ValueError):
                verify_report(report, cases, expected)
            agent[key] = prior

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
    async def test_no_claims_cannot_receive_fabricated_judge_labels(self):
        from eval.evaluate_academic import judge_pair
        provider = AsyncMock()
        for answerable in (True, False):
            row = {"agent": {}, "rag": {}}
            await judge_pair(provider, {"A": [], "B": []}, ["rag", "agent"], row, answerable)
            self.assertEqual(row["judge_tokens"], 0)
            for name in ("rag", "agent"):
                self.assertEqual(row[name]["complete"], not answerable)
                self.assertEqual(row[name]["unsupported"], 0)
        provider.run.assert_not_awaited()

    async def test_wrong_label_count_retries_only_the_same_judge_payload(self):
        from eval.evaluate_academic import judge_pair
        provider = AsyncMock()
        invalid = ModelResult('{"A":{"labels":[],"complete":true},"B":{"labels":[],"complete":false}}',
                              [], [], 1, 13)
        valid = ModelResult('{"A":{"labels":["supported"],"complete":true},"B":{"labels":[],"complete":false}}',
                            [], [], 1, 15)
        provider.run.side_effect = [invalid, valid]
        row = {"agent": {}, "rag": {}}
        data = {"A": [{"text": "claim"}], "B": []}
        await judge_pair(provider, data, ["agent", "rag"], row, True)
        first, second = provider.run.await_args_list
        self.assertEqual(first.args, second.args)
        self.assertTrue(row["agent"]["complete"])
        self.assertEqual((row["judge_tokens"], row["judge_schema_retries"]), (28, 1))
        provider.run.side_effect = [invalid] * 3
        with self.assertRaises(ValueError):
            await judge_pair(provider, data, ["agent", "rag"], row, True)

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
