"""Offline geometry tests with selectable text and actual PDF positioning operators."""
from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, patch

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.ingestion import paper_text
from app.workflow.experiment_tables import experiments
from app.workflow.paper_extract import extract
from tests.unit.test_paper_tables import passages


LEFT = ("We introduce a novel memory encoder for", "distributed reasoning in long-horizon tasks.",
        "Our model does not generalize to new domains.")
RIGHT = ("We evaluate independent test cases and", "observe 81.5% accuracy on MMLU.",
         "Future work should investigate latency.")
TITLE = "Workshop on Small Agents 2026"


def columns():
    # Intentionally use row-major content-stream order to reproduce a merged reading.
    return [(x, 700 - row * 15, text) for row, pair in enumerate(zip(LEFT, RIGHT, strict=True))
            for x, text in zip((46, 319), pair, strict=True)]


def pdf(*pages):
    writer = PdfWriter()
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    for runs in pages:
        page = writer.add_blank_page(612, 792)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        stream = DecodedStreamObject()
        stream.set_data(" ".join(f"BT /F1 10 Tf {x} {y} Td ({text}) Tj ET"
                                 for x, y, text in runs).encode("ascii"))
        page.replace_contents(stream)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def parse_text(text):
    content = paper_text._Passages()
    paper_text._pdf_page(content, 1, Mock(extract_text=Mock(return_value=text)))
    return passages(content.parts)


class LayoutTests(TestCase):
    def test_worker_separates_columns_and_preserves_experimental_header_on_each_page(self):
        table = [(46, 620, "Method"), (190, 620, "Dataset"), (325, 620, "Accuracy"),
                 (46, 604, "Ours"), (190, 604, "GSM8K"), (325, 604, "82%")]
        payload = pdf(*[[(46, 770, TITLE), *columns(), *table, (306, 22, str(n))] for n in range(1, 4)])
        parsed = passages(paper_text._isolated_parse("pdf", payload))
        self.assertEqual(parsed, passages(paper_text._parse("pdf", payload)))
        self.assertEqual(len(parsed), 12)
        for number in range(1, 4):
            offset = 4 * (number - 1)
            rows = parsed[offset:offset + 4]
            self.assertEqual([r["text"] for r in rows],
                             [" ".join(LEFT), " ".join(RIGHT), "Method Dataset Accuracy", "Ours GSM8K 82%"])
            self.assertEqual([r["locator"] for r in rows[:2]], [f"第 {number} 页 · 左栏", f"第 {number} 页 · 右栏"])
            self.assertTrue(all(r["url"].endswith(f"#page={number}") for r in rows))
            experiment, = experiments(rows)
            self.assertEqual((experiment["header_ordinal"], experiment["ordinal"]), (offset + 3, offset + 4))
            self.assertEqual((experiment["dataset"], experiment["metrics"][0]["value"]), ("GSM8K", "82"))
            facts = extract("", rows)
            result, = facts["results"]
            self.assertEqual((result["dataset"], result["value"], result["ordinal"]), ("MMLU", "81.5", offset + 2))
            self.assertEqual(facts["method"]["quote"], " ".join(LEFT[:2]))
            self.assertEqual(facts["limitation"]["quote"], LEFT[-1])

    def test_short_or_inconsistent_runs_keep_original_order(self):
        uneven = columns()
        uneven[3] = (250, 685, RIGHT[1])
        for blocks in (columns()[:4], uneven, sorted(columns(), key=lambda item: item[0])):
            with self.subTest(blocks=blocks):
                parts = paper_text._parse("pdf", pdf(blocks))
                self.assertEqual([p[1] for p in parts], ["第 1 页"])
                self.assertEqual(parts[0][2], " ".join(t for _, _, t in blocks))

    def test_margins_require_repetition_location_and_matching_folios(self):
        page = [(46, 710, TITLE), (46, 690, LEFT[0]), (306, 22, "95")]
        parts = paper_text._parse("pdf", pdf(page, page, page))
        self.assertEqual([p[2] for p in parts], [f"{TITLE} {LEFT[0]} 95"] * 3)
        high = [(46, 770, TITLE), *page[1:]]
        self.assertIn(TITLE, paper_text._parse("pdf", pdf(high, high))[0][2])
        label = [(46, 770, "Method Dataset Accuracy"), *page[1:]]
        self.assertIn("Method Dataset Accuracy", paper_text._parse("pdf", pdf(label, label, label))[0][2])

    def test_soft_hyphen_only_between_letters_in_same_block(self):
        row, = parse_text("We use retriev\u00ad\nal for agent-\nbased tasks.\nGPT-\n4 is 8\u00ad\n2%.")
        self.assertEqual(row["text"], "We use retrieval for agent-based tasks. GPT- 4 is 8\u00ad 2%.")

    def test_horizontal_rule_is_bound_only_immediately_below_a_matching_header(self):
        header = "Model | Dataset | Accuracy"
        rule = "------|---------|---------"
        score = "Atlas | MMLU | 83%"
        rows = parse_text("\n".join((header, rule, score)))
        self.assertTrue(all(paper_text.is_table_passage(p) for p in rows))
        experiment, = experiments(rows)
        self.assertEqual((experiment["header_ordinal"], experiment["ordinal"]), (1, 3))
        for separator in ("---|---", "----|--8--|------", rule + "\n" + rule,
                          "---\t---\t---", "A new table caption"):
            with self.subTest(separator=separator):
                self.assertFalse(experiments(parse_text("\n".join((header, separator, score)))))

    def test_limits_apply_before_margin_removal_and_after_column_splitting(self):
        body = [(46, 770, TITLE), (46, 690, "Body"), (46, 672, "Text")]
        with patch.object(paper_text, "MAX_CHARS", 40), self.assertRaises(paper_text._LimitExceeded):
            paper_text._parse("pdf", pdf(body, body, body))
        with patch.object(paper_text, "MAX_CHUNKS", 1), self.assertRaises(paper_text._LimitExceeded):
            paper_text._parse("pdf", pdf(columns()))
