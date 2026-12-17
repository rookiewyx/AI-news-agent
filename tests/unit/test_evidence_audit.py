"""Audit only previously bound excerpts, preserving paper and experiment provenance."""
from html import escape
from unittest import TestCase

from app.workflow.evidence_audit import audit, markdown


def row(value="81", metric="Recall@10", unit="%", **changes):
    return dict(model="Retriever 7B", dataset="SearchBench v1", ordinal=3,
                conditions=["Split = dev", "Shots = 0"],
                metrics=[dict(metric=metric, value=value, unit=unit, column=5)]) | changes


def paper(number, *experiments, **changes):
    return dict(number=number, has_fulltext=True, method={"quote": "We propose a retriever."},
                limitation={"quote": "The model cannot index PDFs."}, results=[],
                experiments=list(experiments)) | changes


def report(*papers):
    return audit(dict(papers=papers))


class EvidenceAuditTests(TestCase):
    def test_no_papers_or_repeated_single_source_cannot_fill_gaps(self):
        missing = ["论文数量", "全文", "方法", "定量结果", "局限"]
        self.assertEqual(report()["gaps"], missing)
        result = report(paper(1, row(), row("82")), paper(1, row("81")))
        self.assertEqual(result["level"], "weak")
        self.assertEqual(result["gaps"], missing)
        self.assertEqual(result["counts"], dict(papers=1, fulltext=1, method=1, result=1, limitation=1))
        self.assertFalse(result["conflicts"])

    def test_only_quantified_results_count_and_prose_cannot_trigger_conflicts(self):
        point = dict(metric="Recall@10", dataset="SearchBench v1", value="0", unit="%")
        first = paper(1, results=[point, point])
        for value in ("", "+2", "2–3", "NaN"):
            with self.subTest(value=value):
                result = report(first, paper(2, results=[point | dict(value=value)]))
                self.assertEqual(result["level"], "weak")
                self.assertEqual(result["gaps"], ["定量结果"])
        second = paper(2, results=[point | dict(value="95")])
        result = report(first, second)
        self.assertEqual(result["level"], "strong")
        self.assertFalse(result["conflicts"])
        self.assertEqual(report(first, second | dict(method=None))["level"], "weak")
        partial = report(first, second | dict(has_fulltext=False, limitation=None))
        self.assertEqual(partial["level"], "partial")
        self.assertEqual(partial["gaps"], ["全文", "局限"])
        self.assertFalse(report(first, second, paper(3, method=None, limitation=None))["gaps"])

    def test_equal_decimals_are_deduplicated_preserving_first_original_and_ordinal(self):
        first = paper(1, row("81.00"), row("81", ordinal=4))
        self.assertFalse(report(first, paper(2, row("81.0")))["conflicts"])
        second = paper(2, row("81.000001", ordinal=9, conditions=["Shots = 0", "Split = dev"]))
        result = report(first, second)
        self.assertEqual(result["level"], "partial")
        self.assertEqual(result["gaps"], ["数值分歧"])
        self.assertEqual(result["conflicts"], [dict(
            model="Retriever 7B", dataset="SearchBench v1", metric="Recall@10", unit="%",
            conditions=["Shots = 0", "Split = dev"],
            values=[dict(number=1, value="81.00", ordinal=3), dict(number=2, value="81.000001", ordinal=9)])])

    def test_do_not_cherry_pick_a_variant_from_one_paper(self):
        ambiguous = paper(1, row("81"), row("83", ordinal=5))
        self.assertFalse(report(ambiguous, paper(2, row("82")), paper(3, row("89")))["conflicts"])

    def test_versions_cutoffs_protocols_and_unknown_columns_remain_distinct(self):
        for change in (dict(model="Retriever 13B"), dict(model="retriever 7B"), dict(dataset="SearchBench v2"),
                       dict(metric="Recall@1"), dict(unit=""), dict(conditions=["Split = dev"]),
                       dict(conditions=["Split = test", "Shots = 0"]), dict(unknown_columns=True)):
            with self.subTest(change=change):
                self.assertFalse(report(paper(1, row()), paper(2, row("79", **change)))["conflicts"])
        first = paper(1, row("15", "Latency", "ms"))
        self.assertFalse(report(first, paper(2, row("1", "Latency", "s")))["conflicts"])
        self.assertTrue(report(first, paper(2, row("12", "Latency", "ms")))["conflicts"])

    def test_matching_placeholders_do_not_identify_a_model_dataset_protocol_or_scale(self):
        for change in (dict(model="Our model"), dict(model="Ours"), dict(model="本文方法"), dict(model="Baseline"),
                       dict(dataset=""), dict(dataset="N/A"), dict(dataset="Our data"), dict(unit=""), dict(conditions=[]),
                       dict(conditions=["Split = ?"]), dict(conditions=["Split = dev", "split = test"])):
            with self.subTest(change=change):
                result = report(paper(1, row(**change)), paper(2, row("79", **change)))
                self.assertFalse(result["conflicts"])
                self.assertEqual(result["counts"]["result"], 2)

    def test_markdown_escapes_untrusted_labels_and_preserves_references(self):
        labels = dict(model="M<x>", dataset="A&B", conditions=["Prompt = <tag>"])
        result = report(paper(1, row(**labels)), paper(2, row("79", **labels)))
        text = "\n".join(markdown(result, escape))
        self.assertIn("待复核数值分歧", text)
        self.assertIn("M&lt;x&gt; · A&amp;B · Recall@10 · Prompt = &lt;tag&gt;", text)
        self.assertIn("[1] 81%、[2] 79%", text)
        self.assertNotIn("待复核数值分歧", "\n".join(markdown(report(), escape)))
