"""Offline, source-preserving extraction from already-authorized paper passages."""
from unittest import TestCase

from app.workflow.paper_extract import extract, valid_measurement


def passage(ordinal, section, text):
    return {"ordinal": ordinal, "section": section, "text": text,
            "locator": f"第 {ordinal} 段", "url": f"https://arxiv.org/html/2501.12345#p{ordinal}"}


class PaperExtractTests(TestCase):
    def test_limitations_must_not_come_from_motivation_or_optimizer_configuration(self):
        for sentence in ("These limitations motivate a new framework.",
                         "Existing memory retrieval methods fail to transfer to other tasks.",
                         "Gradients are limited to the router parameters.",
                         "我们克服了已有方法的局限。"):
            self.assertIsNone(extract("", [passage(1, "Introduction", sentence)])["limitation"])
        own = "Our study focuses on text-only inputs."
        result = extract("The model cannot answer in French.", [passage(1, "Limitation", own)])
        self.assertEqual(result["limitation"]["quote"], own)
        mixed = "We propose a new verifier. Our verifier cannot check provenance. We achieve F1 of 83%."
        result = extract("", [passage(2, "5 Related work and limitations", mixed)])
        self.assertEqual(result["limitation"]["quote"], "Our verifier cannot check provenance.")
        self.assertIsNone(result["method"])
        self.assertFalse(result["results"])
        main = "A major limitation is the lack of multilingual training data."
        self.assertEqual(extract("", [passage(1, "PDF 正文", main)])["limitation"]["quote"], main)
        named = "Rival cannot verify authorship. Atlas cannot recognize images."
        result = extract("", [passage(1, "Related Work & Limitations", named)], title="Atlas: A new tool")
        self.assertEqual(result["limitation"]["quote"], "Atlas cannot recognize images.")

    def test_pass_cutoff_is_not_accuracy(self):
        result, = extract("On HumanEval, we achieve 87% pass@5 accuracy.", [])["results"]
        self.assertEqual((result["metric"], result["value"], result["dataset"]), ("Pass@5", "87", "HumanEval"))
        for phrase in ("Other@10 accuracy", "Other@ 10 accuracy", "Pass@5 accuracy"):
            self.assertFalse(any(r["value"] for r in extract(phrase, [])["results"]))

    def test_relative_changes_and_mixed_units_stay_as_verbatim_results(self):
        text = r"The method reduces costs by 42$\%$ and improves throughput by 1.8x."
        result, = extract(text, [])["results"]
        self.assertEqual(result["quote"], text)
        self.assertEqual(result["value"], "")
        absolute, = extract(r"On SampleBench, accuracy is 83.5$\%$.", [])["results"]
        self.assertEqual((absolute["value"], absolute["unit"]), ("83.5", "%"))

    def test_training_configuration_does_not_displace_the_method(self):
        intro = "We introduce a gated decoder for document generation."
        body = [passage(1, "Methods", "We use a batch size of 16 with a constant learning rate."),
                passage(2, "Methods", "Some implementation details are in the appendix.")]
        self.assertEqual(extract(intro, body)["method"]["quote"], intro)
        self.assertIsNone(extract("", body[:1])["method"])

    def test_full_text_precedes_abstract_per_field_and_quotes_are_unmodified(self):
        method = "We propose  a gated memory encoder for retrieval."
        score = "Our system achieves 82.4% accuracy on MMLU."
        limit = "However, the model cannot handle unseen tools."
        summary = "We use a memory module. " + limit
        sections = [passage(1, "1 Related work", "We propose an unrelated method."),
                    passage(2, "2 Methods", method + " The paper was released in 2023."),
                    passage(3, "3 Results", "We ran 500 trials. " + score),
                    passage(4, "References", "An accuracy of 99% on MMLU.")]
        found = extract(summary, iter(sections))
        self.assertEqual((found["method"]["quote"], found["method"]["ordinal"]), (method, 2))
        self.assertEqual((found["limitation"]["quote"], found["limitation"]["ordinal"]), (limit, 0))
        self.assertEqual(found["results"], [dict(quote=score, ordinal=3, metric="Accuracy",
                                                 dataset="MMLU", value="82.4", unit="%")])
        for field in ("method", "limitation"):
            self.assertTrue(valid_measurement(found[field]))
            self.assertEqual(found[field]["metric"], "")

    def test_chinese_abstract_and_full_width_percent(self):
        a = "我们提出了一种分层检索方法。"
        b = "在 AlphaBench 数据集上，召回率@10达到 87.50％。"
        c = "本方法仅适用于短文本。"
        found = extract(a + b + c, [])
        self.assertEqual(found["method"]["quote"], a)
        self.assertEqual(found["limitation"]["quote"], c)
        self.assertEqual(found["results"], [dict(quote=b, ordinal=0, metric="Recall@10",
                                                 dataset="AlphaBench", value="87.50", unit="％")])

    def test_multiple_metrics_must_remain_bound_to_their_own_values(self):
        text = "On SQuAD v2.0, we reach 81% accuracy and an F1 score of 0.84."
        first, second = extract(text, [])["results"]
        self.assertEqual([(f["metric"], f["value"], f["unit"]) for f in (first, second)],
                         [("Accuracy", "81", "%"), ("F1", "0.84", "")])
        for item in (first, second):
            self.assertEqual(item["dataset"], "SQuAD v2.0")
            self.assertEqual(item["quote"], text)
            self.assertTrue(valid_measurement(item))
        for change in (dict(value="0.84", unit=""), dict(dataset="SQuAD"), dict(metric="F1"), dict(unit="")):
            self.assertFalse(valid_measurement(first | change))
        self.assertFalse(valid_measurement({}))

    def test_time_units_cutoffs_and_scales_are_not_silently_converted(self):
        for sentence, metric, value, unit in (
            ("On A100, latency was 17.3 ms.", "Latency", "17.3", "ms"),
            ("在 GPU 上推理延迟为 15 毫秒。", "Latency", "15", "毫秒"),
            ("NDCG@10=0.605.", "NDCG@10", "0.605", ""),
            ("The Macro-F1 score is 85.0.", "Macro-F1", "85.0", ""),
            ("F1: 90.8%.", "F1", "90.8", "%"),
            ("Recall@5 69.4%.", "Recall@5", "69.4", "%"),
        ):
            with self.subTest(sentence):
                item, = extract(sentence, [])["results"]
                self.assertEqual((item["metric"], item["value"], item["unit"]), (metric, value, unit))
                self.assertEqual(item["dataset"], "")

    def test_one_number_between_metrics_and_cutoffs_are_not_shared(self):
        text = "On TestBench, Accuracy 82% F1."
        row, = extract(text, [])["results"]
        self.assertEqual((row["quote"], row["metric"], row["value"]), (text, "", ""))
        self.assertFalse(valid_measurement(row | dict(metric="F1", dataset="TestBench", value="82", unit="%")))
        self.assertFalse(any(f["value"] for f in extract("On TestBench, Recall@10 Precision.", [])["results"]))
        separate = extract("On TestBench, Accuracy 82% and F1 82%.", [])["results"]
        self.assertEqual([f["metric"] for f in separate], ["Accuracy", "F1"])

    def test_do_not_promote_relative_baseline_ambiguous_or_irrelevant_numbers(self):
        for sentence in (
            "Accuracy improved by 8.6% on MMLU.",
            "Our model achieves 2.3% higher accuracy than the baseline.",
            "在 MMLU 上，准确率比基线提高 6.5 个百分点。",
            "We achieved a 15% latency reduction.",
            "Achieving an accuracy of 85% is a target.",
            "The system did not reach 87% accuracy.",
            "Accuracy was 71% to 84% on TestBench.",
            "Recall@10 is 0.91 ± 0.5.",
            "We trained on 3 GPUs for 50 epochs in 2024.",
            "We report Accuracy 2024 results elsewhere.",
            "The accuracy threshold was 95%.",
            "Our goal is an accuracy of 97% on GSM8K.",
            "在 GSM8K 数据集上，模型没有达到 95% 的准确率。",
            "Our system would achieve 88% accuracy under the new assumptions.",
            "The latency is 92.",
            "Accuracy is 91.5 ms.",
            "We report F1 between 0.69 and 0.75.",
        ):
            with self.subTest(sentence):
                found = extract(sentence, [])["results"]
                self.assertFalse(any(item["value"] or item["metric"] for item in found))
        self.assertEqual(extract("The baseline achieves 82% accuracy on MMLU.", [])["results"], [])

    def test_no_dataset_carryover_or_guess_between_tasks(self):
        for text in ("We train on AlphaBench. Accuracy is 92.0%.",
                     "Accuracy is 92% on AlphaBench and BetaBench.",
                     "We report 90% accuracy on AlphaBench and F1 0.94 on BetaBench."):
            rows = extract(text, [])["results"]
            self.assertTrue(rows)
            self.assertFalse(any(row["dataset"] for row in rows))

    def test_do_not_collapse_rank_cutoffs_or_dataset_versions(self):
        examples = (
            ("Top-5 accuracy is 94% on Dataset A.", "Top-5 Accuracy", "Dataset A"),
            ("On MiniBench v1, R@5 was 0.82.", "Recall@5", "MiniBench v1"),
            ("On MiniBench v2, Hits@10 was 83.6%.", "Hits@10", "MiniBench v2"),
            ("On SQuAD version 2.0 we achieve F1 of 64.7%.", "F1", "SQuAD version 2.0"),
        )
        for quote, metric, dataset in examples:
            item, = extract(quote, [])["results"]
            self.assertEqual((item["metric"], item["dataset"]), (metric, dataset))
            self.assertTrue(valid_measurement(item))
        self.assertFalse(valid_measurement(item | {"quote": "We train on MiniBench v2. Hits@10 was 83.6%."}))

    def test_duplicate_lines_and_result_budget(self):
        text = "On MS MARCO, Recall@10 is 0.92."
        rows = [passage(i, "Results", text) for i in range(1, 5)]
        rows += [passage(i, "Results", f"On MemoryBench, Precision@{i} is 90%.") for i in range(5, 12)]
        found = extract(text, rows)["results"]
        self.assertEqual([item["ordinal"] for item in found], [1, 5, 6])
        self.assertEqual(found[0]["dataset"], "MS MARCO")

    def test_missing_data_and_oversize_sentence(self):
        for text in ("", "A heading.", "We propose " + "a" * 419 + " with 80% accuracy."):
            self.assertEqual(extract(text, []), {"method": None, "results": [], "limitation": None})

    def test_conflict_outside_the_result_limit_preserves_quote_without_point_estimate(self):
        lines = ["On WikiQA, accuracy is 89.5%.", "On WikiQA, F1 is 0.91.", "On WikiQA, recall is 0.97.",
                 "On WikiQA, accuracy is 86.3%."]
        rows = [passage(i, "Results", text) for i, text in enumerate(lines, 1)]
        found = extract("", rows)["results"]
        self.assertEqual([f["quote"] for f in found], lines[:3])
        self.assertEqual([f["value"] for f in found], ["", "0.91", "0.97"])
        self.assertTrue(all(valid_measurement(f) for f in found))
