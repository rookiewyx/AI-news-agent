"""A cell can be cited only with the right column and original row."""
from unittest import TestCase

from app.ingestion.paper_text import _parse
from app.workflow.experiment_tables import experiments, ROW_LIMIT
from app.workflow.paper_extract import extract
from tests.unit.test_paper_tables import html, passages, positioned_pdf


def rows(headers, cells):
    return html("<tr>" + "".join(f"<th>{label}</th>" for label in headers) + "</tr><tr>"
                + "".join(f"<td>{value}</td>" for value in cells) + "</tr>")


class ExperimentTables(TestCase):
    def test_task_metrics_keep_qualifiers_and_require_unambiguous_units(self):
        row, = experiments(rows(["Method", "Retrieval Hit Rate", "Average Coverage", "Complete Retrieval Rate"],
                                ["Memory", "0.82", "0.72", "0.69"]))
        self.assertEqual([m["metric"] for m in row["metrics"]],
                         ["Retrieval Hit Rate", "Average Coverage", "Complete Retrieval Rate"])
        self.assertTrue(all(not m["unit"] for m in row["metrics"]))
        header = r"False-support runs (%) \downarrow"
        item, = experiments(rows(["Decision rule", header, "Final true acc. (%)"], ["Method A", "37", "85"]))
        self.assertIn(header, item["header_quote"])
        self.assertEqual(item["metrics"][0], dict(column=2, metric="False-support runs", value="37", unit="%"))
        self.assertEqual(item["metrics"][1]["metric"], "Final true acc")
        self.assertFalse(experiments(rows(["Procedure", "False-support runs"], ["A", "30"])))
        self.assertFalse(experiments(rows(["Procedure", "False-support runs (%) ±"], ["A", "30"])))
        self.assertFalse(experiments(rows(["Method", "Mean gain"], ["A", "30"])))

    def test_unrecognized_protocol_fields_keep_values_but_prevent_alignment(self):
        labels = ["Model", "Dataset", "Split", "Accuracy (%)", "Temperature"]
        values = ["GPT-4", "MMLU", "test", "89", "0.7"]
        row, = experiments(rows(labels, values))
        self.assertEqual(row["metrics"][0]["value"], "89")
        self.assertTrue(row["unknown_columns"])
        self.assertFalse(experiments(rows(labels[:-1], values[:-1]))[0]["unknown_columns"])

    def test_pass_abbreviation_and_success_percent_only(self):
        data = rows(["Approach", "Self-reflection", "Pass@3 (Acc)", "Pass@3 accuracy (std)"],
                    ["Trial 1", "True", "0.73", "0.05"])
        row, = experiments(data)
        self.assertEqual(row["conditions"], ["Self-reflection = True"])
        self.assertEqual(row["metrics"], [dict(column=3, metric="Pass@3", value="0.73", unit="")])
        row, = experiments(rows(["Method", "Success"], ["Trial", "32%"]))
        self.assertEqual(row["metrics"][0]["metric"], "Success Rate")
        self.assertFalse(experiments(rows(["Method", "Success"], ["Trial", "32"])))

    def test_measurements_come_from_column_labels_with_exact_row_and_header(self):
        data = rows(["方法", "数据集", "Split", "Accuracy (%) ↑", "Macro-F1", "延迟 (ms)"],
                    ["GPT 4o", "GSM-8K", "dev", "84.2", "0.8", "18"])
        row, = experiments(data)
        self.assertEqual((row["model"], row["dataset"], row["conditions"]), ("GPT-4o", "GSM8K", ["Split = dev"]))
        self.assertEqual((row["header_quote"], row["quote"]), (data[0]["text"], data[1]["text"]))
        self.assertEqual([tuple(p.values()) for p in row["metrics"]],
                         [(4, "Accuracy", "84.2", "%"), (5, "Macro-F1", "0.8", ""), (6, "Latency", "18", "ms")])
        self.assertFalse(experiments(data[1:]))
        self.assertFalse(extract("", data)["results"])

    def test_real_pdf_reader_keeps_model_dataset_and_page(self):
        row, = experiments(passages(_parse("pdf", positioned_pdf())))
        self.assertEqual((row["model"], row["dataset"], row["locator"]), ("Our model", "MMLU", "第 2 页"))
        self.assertEqual(row["metrics"], [dict(column=3, metric="Accuracy", value="82.4", unit="%")])

    def test_do_not_compare_bounds_changes_or_unidentified_columns(self):
        for label, value in [("Accuracy", "+3.2%"), ("Accuracy", "83 ± 1.2"), ("F1", "0.2–0.4"),
                             ("F1", "N/A"), ("Recall", "92 ms"), ("Latency (ms)", "1 s"),
                             ("Latency", "33"), ("Δ Accuracy", "5%"), ("Success Rate", "500%")]:
            with self.subTest(label=label, value=value):
                self.assertFalse(experiments(rows(["Model", label], ["Base", value])))
        self.assertFalse(experiments(rows(["Method", "Acc.", "Accuracy"], ["Ours", "85%", "92%"])))
        self.assertFalse(experiments(rows(["Method", "Acc.", "Accuracy"], ["Ours", "85-87%", "92%"])))
        self.assertFalse(experiments(rows(["Dataset", "F1"], ["SQuAD", "89.4"])))

    def test_versions_cutoffs_and_missing_dataset(self):
        data = rows(["Model", "Dataset", "Pass@1", "Recall@10"], ["GPT-4-32k", "MMLU-Pro", "82%", "0.92"])
        row, = experiments(data)
        self.assertEqual((row["model"], row["dataset"]), ("GPT-4-32k", "MMLU-Pro"))
        self.assertEqual([m["metric"] for m in row["metrics"]], ["Pass@1", "Recall@10"])
        self.assertEqual(experiments(rows(["Method", "F1"], ["Ours", "0.84"]))[0]["dataset"], "")

    def test_bound_and_preserve_source_order_including_baselines(self):
        data = html("<tr><th>Method</th><th>Accuracy</th></tr>" +
                    "".join(f"<tr><td>Base {n}</td><td>{n}%</td></tr>" for n in range(ROW_LIMIT + 4)))
        self.assertEqual([r["model"] for r in experiments(data)], [f"Base {n}" for n in range(ROW_LIMIT)])
