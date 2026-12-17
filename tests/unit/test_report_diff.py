"""Version deltas use just the two public frozen reports, never the current library."""
from copy import deepcopy
from html import escape
import json
from unittest import TestCase

from app.workflow.evidence_audit import audit
from app.workflow.report_diff import compare, markdown


def report(*keys):
    sources, papers = [], []
    for n, key in enumerate(keys, 1):
        sources.append(dict(number=n, title=f"Title {key}", revision=1, summary=f"Abstract {key}"))
        table = dict(model="Orion 7B", dataset="Bench v1", conditions=["Split = test", "Shots = 3"],
                     ordinal=4, metrics=[dict(metric="Accuracy", unit="%", value="80" if key == "a" else "81",
                                              column=4)])
        papers.append(dict(number=n, has_fulltext=True, method=dict(quote="We introduce a retriever.", ordinal=1),
                           results=[], experiments=[table], limitation=dict(quote="It cannot translate.")))
    comparison = dict(papers=papers)
    comparison["audit"] = audit(comparison)
    return dict(paper_ids=list(keys), sources=sources, comparison=comparison)


class ReportDiffTests(TestCase):
    def test_first_report_and_unfinished_snapshot(self):
        current = report("a", "b")
        first = compare({}, current)
        self.assertTrue(first["has_changes"])
        self.assertEqual(first["added"], [dict(id="a", title="Title a"), dict(id="b", title="Title b")])
        self.assertFalse(first["opened"])
        self.assertEqual(first["conflicts_added"], 0)
        self.assertIn("首版", "\n".join(markdown(first, escape)))
        for interrupted in ({}, dict(sources=current["sources"], paper_ids=["a", "b"]),
                            current | dict(paper_ids=["a", "a"]), current | dict(sources=current["sources"][:1])):
            delta = compare(current, interrupted)
            self.assertFalse(delta["has_changes"])
            self.assertFalse(delta["removed"])
            self.assertFalse(delta["resolved"])
            self.assertEqual(delta["conflicts_removed"], 0)
            self.assertIn("尚无完整对比", "\n".join(markdown(delta, escape)))

    def test_permutation_renumbering_and_decimal_format_are_not_changes(self):
        old, new = report("a", "b"), report("b", "a")
        paper = new["comparison"]["papers"][0]
        paper["method"].update(ordinal=9, url="new anchor")
        row = paper["experiments"][0]
        row["conditions"].reverse()
        row["ordinal"] = 8
        row["metrics"][0].update(value="81.000", column=2)
        new["comparison"]["audit"] = audit(new["comparison"])
        original = deepcopy((old, new))
        delta = compare(old, new)
        self.assertFalse(delta["has_changes"])
        self.assertEqual((delta["conflicts_added"], delta["conflicts_removed"]), (0, 0))
        self.assertEqual((old, new), original)
        self.assertIn("未发现变化", "\n".join(markdown(delta, escape)))

    def test_added_and_dropped_titles_and_all_evidence_fields(self):
        old, new = report("a", "b"), report("c", "a")
        new["sources"][1].update(title="New title", revision=2, summary="Changed abstract")
        new["comparison"]["papers"][1].update(
            has_fulltext=False, limitation=None, method=dict(quote="We instead use a ranker."),
            experiments=[], results=[dict(quote="On Foo, F1 is 0.9.", metric="F1", value="0.9", unit="")])
        new["comparison"]["audit"] = audit(new["comparison"])
        delta = compare(old, new)
        self.assertEqual(delta["removed"], [dict(id="b", title="Title b")])
        self.assertEqual(delta["added"], [dict(id="c", title="Title c")])
        self.assertEqual(delta["changed"], [dict(
            id="a", title="New title", before_revision=1, after_revision=2,
            fields=["标题", "版本", "摘要", "全文", "方法", "实验结果", "实验表", "局限"])])
        self.assertEqual(delta["resolved"], ["数值分歧"])
        self.assertEqual(delta["opened"], ["全文", "局限"])
        self.assertEqual(delta["conflicts_removed"], 1)
        self.assertEqual(delta["conflicts_added"], 0)
        self.assertTrue(delta["has_changes"])
        text = "\n".join(markdown(delta, escape))
        for term in ("v1 → v2", "Title b", "Title c", "New title", "数值分歧", "全文、局限", "未再检出 1 组"):
            self.assertIn(term, text)
        self.assertNotIn("Changed abstract", json.dumps(delta))

    def test_delta_compares_excerpts_without_requiring_a_revision_bump(self):
        old = report("a", "b")
        point = dict(quote="Accuracy is 80%.", metric="Accuracy", value="80", unit="%", dataset="Bench")
        old["comparison"]["papers"][0]["results"] = [point, point | dict(dataset="Bench 2")]
        new = deepcopy(old)
        results = new["comparison"]["papers"][0]["results"]
        results.reverse()
        self.assertFalse(compare(old, new)["has_changes"])
        for key, value in (("quote", "We report 80% accuracy."), ("dataset", "Bench 3"), ("metric", "Recall")):
            with self.subTest(field=key):
                changed = deepcopy(old)
                changed["comparison"]["papers"][0]["results"][0][key] = value
                self.assertEqual(compare(old, changed)["changed"][0]["fields"], ["实验结果"])

    def test_references_follow_paper_ids_and_report_changes_on_the_citing_paper(self):
        old, new = report("a", "b", "c"), report("c", "a", "b")
        old["comparison"]["references"] = [dict(from_number=1, to_number=2)]
        new["comparison"]["references"] = [dict(from_number=2, to_number=3)]
        self.assertFalse(compare(old, new)["has_changes"])

        # Same number of edges, but a now cites c instead of b.
        new["comparison"]["references"][0]["to_number"] = 1
        delta = compare(old, new)
        self.assertTrue(delta["has_changes"])
        self.assertEqual([(item["id"], item["fields"]) for item in delta["changed"]], [("a", ["引用关系"])])
        self.assertIn("引用关系", "\n".join(markdown(delta, escape)))
        new["comparison"]["references"] = []
        self.assertTrue(compare(old, new)["has_changes"])
        self.assertTrue(compare(new, old)["has_changes"])

    def test_first_publication_date_correction_without_a_new_revision(self):
        old = report("a", "b")
        old["sources"][0]["published_at"] = "2026-10-03T00:00:00+00:00"
        new = deepcopy(old)
        new["sources"][0]["published_at"] = "2026-10-01T00:00:00+00:00"
        delta = compare(old, new)
        self.assertTrue(delta["has_changes"])
        self.assertEqual(delta["changed"], [dict(id="a", title="Title a", fields=["首发时间"],
                                                  before_revision=1, after_revision=1)])
        self.assertIn("首发时间", "\n".join(markdown(delta, escape)))

    def test_conflicts_track_paper_assignment_and_conditions_not_group_count(self):
        old = report("a", "b")
        for key, value in (("model", "Orion 8B"), ("dataset", "Bench v2"), ("metric", "Recall"),
                           ("unit", "ms"), ("conditions", ["Split = dev"])):
            with self.subTest(field=key):
                new = deepcopy(old)
                new["comparison"]["audit"]["conflicts"][0][key] = value
                delta = compare(old, new)
                self.assertTrue(delta["has_changes"])
                self.assertEqual((delta["conflicts_removed"], delta["conflicts_added"]), (1, 1))
        swap = deepcopy(old)
        for n, paper in enumerate(swap["comparison"]["papers"]):
            paper["experiments"][0]["metrics"][0]["value"] = str(81 - n)
        swap["comparison"]["audit"] = audit(swap["comparison"])
        swapped = compare(old, swap)
        self.assertEqual([item["fields"] for item in swapped["changed"]], [["实验表"], ["实验表"]])
        self.assertEqual((swapped["conflicts_removed"], swapped["conflicts_added"]), (1, 1))
        different_ids = compare(old, report("a", "c"))
        self.assertEqual((different_ids["conflicts_removed"], different_ids["conflicts_added"]), (1, 1))

    def test_unknown_column_changes_and_untrusted_titles(self):
        old = report("a", "b")
        row = old["comparison"]["papers"][0]["experiments"][0]
        row.update(unknown_columns=True, quote="Orion 0.2", header_quote="Model temperature")
        new = deepcopy(old)
        new["comparison"]["papers"][0]["experiments"][0]["quote"] = "Orion 0.8"
        new["sources"][0]["title"] = "Example\n<img src=bad>"
        delta = compare(old, new)
        self.assertEqual(delta["changed"][0]["fields"], ["标题", "实验表"])
        text = "\n".join(markdown(delta, escape))
        self.assertIn("Example &lt;img src=bad&gt;", text)
        self.assertNotIn("<img", text)

    def test_equalized_measurements_change_the_coverage_label(self):
        old = report("a", "b")
        new = deepcopy(old)
        new["comparison"]["papers"][1]["experiments"][0]["metrics"][0]["value"] = "80.0"
        new["comparison"]["audit"] = audit(new["comparison"])
        delta = compare(old, new)
        self.assertEqual((delta["before_label"], delta["after_label"]), ("部分支撑", "支撑较强"))
        self.assertEqual(delta["resolved"], ["数值分歧"])
        self.assertIn("由「部分支撑」变为「支撑较强」", "\n".join(markdown(delta, escape)))
