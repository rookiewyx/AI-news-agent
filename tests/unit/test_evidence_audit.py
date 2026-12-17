"""Audit only previously bound excerpts, preserving paper and experiment provenance."""
from html import escape
from unittest import TestCase

from app.workflow.evidence_audit import audit, markdown
from app.workflow.experiment_tables import experiments
from tests.unit.test_experiment_tables import rows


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


class AlignmentTests(TestCase):
    def test_real_table_parser_binds_columns_after_permutation_and_label_normalization(self):
        one = experiments(rows(["Model", "Dataset", "Split", "Shots", "Accuracy (%)", "Recall@5"],
                               ["GPT 4", "GSM-8K", "test", "0", "73.0", "91%"]))
        two = experiments(rows(["Model", "Acc.", "Dataset", "Shots", "Recall@5", "Split"],
                               ["GPT-4", "73%", "GSM8K", "0", "92%", "test"]))
        result = report(paper(1, *one), paper(2, *two))
        alignment = result["alignment"]
        self.assertEqual((alignment["aligned"], alignment["blocked"]), (2, 0))
        match, conflict = alignment["examples"]
        self.assertEqual([r["status"] for r in (match, conflict)], ["match", "conflict"])
        self.assertEqual(match["left"]["value"], "73.0")
        self.assertEqual(match["right"]["value"], "73")
        self.assertEqual(conflict["left"]["metric"], result["conflicts"][0]["metric"])
        for key, number, original in (("left", 1, one[0]), ("right", 2, two[0])):
            for item in (match, conflict):
                point = item[key]
                self.assertEqual(point["number"], number)
                self.assertEqual(point["ordinal"], original["ordinal"])
                self.assertEqual(point["locator"], original["locator"])
                cell, = [m for m in original["metrics"] if m["column"] == point["column"]]
                self.assertTrue(all(point[field] == value for field, value in cell.items()))

    def test_each_incompatible_field_has_a_reason_even_with_equal_scores(self):
        for changes, reason in [
            (dict(model="Retriever 13B"), "模型或版本不同"), (dict(dataset="SearchBench v2"), "数据集或版本不同"),
            (dict(metric="Recall@1"), "指标或截断位不同"), (dict(unknown_columns=True), "表格含未识别的列"),
            (dict(conditions=["Split = test", "Shots = 0"]), "评测条件取值不同"),
            (dict(conditions=["Split = dev"]), "评测条件字段不同"),
        ]:
            with self.subTest(changes=changes):
                result = report(paper(1, row()), paper(2, row(**changes)))["alignment"]
                self.assertEqual((result["aligned"], result["blocked"]), (0, 1))
                self.assertEqual(result["examples"][0]["reasons"], [reason])
        seconds = paper(1, row("1", "Latency", "s"))
        millis = paper(2, row("1000", "Latency", "ms"))
        pair, = report(seconds, millis)["alignment"]["examples"]
        self.assertEqual(pair["reasons"], ["单位不同"])

    def test_matching_unknowns_and_duplicate_conditions_are_never_an_agreement(self):
        for changes, reason in [
            (dict(model="Ours"), "模型未明确"), (dict(dataset=""), "数据集未明确"),
            (dict(unit=""), "单位未明确"), (dict(conditions=[]), "未列明评测条件"),
            (dict(conditions=["Budget = not reported"]), "评测条件不完整"),
            (dict(conditions=["Shots = 0", "shots = 4"]), "评测条件字段重复"),
        ]:
            with self.subTest(changes=changes):
                result = report(paper(1, row(**changes)), paper(2, row(**changes)))
                item, = result["alignment"]["examples"]
                self.assertEqual(item["status"], "blocked")
                self.assertEqual(item["reasons"], [reason])
                self.assertFalse(result["conflicts"])

    def test_unique_scores_cannot_hide_an_ambiguous_third_paper(self):
        result = report(paper(1, row("82", ordinal=2), row("83", ordinal=3)),
                        paper(2, row("81")), paper(3, row("81.00")))
        alignment = result["alignment"]
        self.assertEqual((alignment["aligned"], alignment["blocked"]), (0, 5))
        self.assertTrue(all("同篇论文" in item["reasons"][0] for item in alignment["examples"]))
        self.assertFalse(result["conflicts"])

    def test_duplicate_point_is_counted_once_and_unrelated_rows_are_skipped(self):
        source = paper(1, row("81.0", ordinal=3), row("81.00", ordinal=4))
        item = report(source, paper(2, row()))["alignment"]
        self.assertEqual((item["aligned"], item["blocked"]), (1, 0))
        self.assertEqual(item["examples"][0]["left"]["ordinal"], 3)
        for other in (paper(1, row()), paper(2, row(model="Encoder", dataset="Other data")),
                      paper(2, results=[dict(metric="Recall@10", value="80", unit="%")])):
            with self.subTest(other=other):
                self.assertEqual(report(source, other)["alignment"], dict(aligned=0, blocked=0, examples=[]))

    def test_unknown_labels_are_not_a_second_shared_identifier(self):
        for fields in (dict(dataset=""), dict(model="Ours"), dict(model="N/A", dataset="")):
            left = paper(1, row(**fields))
            right = paper(2, row(**fields, metric="Accuracy"))
            self.assertEqual(report(left, right)["alignment"]["examples"], [])

    def test_sample_limit_does_not_truncate_counts_or_hide_rare_outcomes(self):
        def experiments_for(n):
            return [row(str(73 + (n if i == 6 else 0)), model=f"Atlas {i}", ordinal=i + 1,
                        unknown_columns=i == 7) for i in range(8)]
        alignment = report(*(paper(n, *experiments_for(n)) for n in range(1, 6)))["alignment"]
        self.assertEqual((alignment["aligned"], alignment["blocked"]), (70, 10))
        self.assertEqual(len(alignment["examples"]), 8)
        self.assertEqual({e["status"] for e in alignment["examples"]}, {"match", "conflict", "blocked"})

    def test_markdown_contains_each_side_and_reason_and_accepts_legacy_reports(self):
        result = report(paper(1, row(model="M<x>", locator="第 4 页")),
                        paper(2, row(model="M<x>", metric="Recall@1", locator="第 2 段")))
        text = "\n".join(markdown(result, escape))
        for part in ("跨论文实验条件对齐", "未对齐 1 对", "指标或截断位不同", "[1] M&lt;x&gt;",
                     "第 4 页 · 第 5 列", "[2] M&lt;x&gt;", "第 2 段 · 第 5 列"):
            self.assertIn(part, text)
        self.assertNotIn("M<x>", text)
        del result["alignment"]
        self.assertNotIn("跨论文实验条件对齐", "\n".join(markdown(result, escape)))
