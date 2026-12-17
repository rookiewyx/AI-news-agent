"""Offline parser tests with generated, selectable-text PDFs and LaTeXML-like HTML."""
from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.ingestion.paper_text import (
    _Passages, _isolated_parse, _parse, _pdf_page, is_table_passage, table_rows,
)


def passages(parts):
    fmt = "pdf" if parts[0][0] == "PDF 正文" else "html"
    return [dict(ordinal=n, section=s, locator=l, text=t, url=f"https://arxiv.org/{fmt}/2501.12345v2#{f}",
                 article_id="A", format=fmt, revision=2) for n, (s, l, t, f) in enumerate(parts, 1)]


def html(rows):
    return passages(_parse("html", f"<article><table>{rows}</table></article>".encode()))


def positioned_pdf():
    writer = PdfWriter()
    writer.add_blank_page(450, 450)
    page = writer.add_blank_page(450, 450)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    # Separate text objects with x/y coordinates, no explicit spaces between fields.
    stream = DecodedStreamObject()
    lines = [(390, ["Source text before."]), (360, ["Method", "Dataset", "Accuracy"]),
             (340, ["Our model", "MMLU", "82.4%"]), (312, ["Source text after."])]
    stream.set_data(" ".join(f"BT /F1 12 Tf {20 + i * 120} {y} Td ({text}) Tj ET"
                             for y, row in lines for i, text in enumerate(row)).encode())
    page[NameObject("/Contents")] = stream
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


class TableTests(TestCase):
    def test_html_anchors_multitoken_cells_and_worker_parity(self):
        payload = b"""<article><h2>Experiments</h2><p>Introduction</p><table id="T1">
            <thead><tr id="head"><td>Model</td><td>Data set</td><td>Macro F1</td></tr></thead>
            <tbody><tr id="base"><th scope="row">Baseline</th><td>MMLU</td><td>0.7</td></tr>
            <tr id="ours"><th>Our <em>model</em></th><td><p>SQuAD v2</p></td>
            <td><math alttext="0.82"><mn>0.82</mn></math></td></tr></tbody></table>
            <p>Discussion</p></article>"""
        local = passages(_parse("html", payload))
        self.assertEqual(passages(_isolated_parse("html", payload)), local)
        self.assertEqual([is_table_passage(p) for p in local], [False, True, True, True, False])
        first, last = table_rows(local)
        self.assertEqual(first["cells"], ["Baseline", "MMLU", "0.7"])
        self.assertEqual(last["headers"], ["Model", "Data set", "Macro F1"])
        self.assertEqual(last["cells"], ["Our model", "SQuAD v2", "0.82"])
        self.assertEqual(last["row"]["text"], "Our model SQuAD v2 0.82")
        self.assertTrue(last["header"]["url"].endswith("#head"))
        self.assertTrue(last["row"]["url"].endswith("#ours"))
        self.assertEqual(table_rows([last["header"], last["row"]]), [last])
        self.assertEqual(table_rows([first["row"], last["row"]]), [])

    def test_header_identity_and_cell_boundaries_checked_again_on_read(self):
        head, row = html("<tr><td>模型</td><td>准确率</td></tr><tr><td>本文模型</td><td>86%</td></tr>")
        self.assertEqual(table_rows([head, row])[0]["cells"], ["本文模型", "86%"])
        for changed in (dict(article_id="B"), dict(revision=3), dict(section="Elsewhere"),
                        dict(ordinal=1), dict(url="https://arxiv.org/html/2501.12345v1"),
                        dict(locator=row["locator"].replace("4/3", "2/5")), dict(locator="第 4 段"),
                        dict(text="本文模型 86.2%")):
            with self.subTest(changed=changed):
                self.assertFalse(table_rows([head, row | changed]))

    def test_unreliable_grid_only_retains_text(self):
        header = "<tr><th>Method</th><th>Accuracy</th></tr>"
        line = "<tr><td>Ours</td><td>93%</td></tr>"
        for rows in (line, header + line.replace("<td>", "<td colspan='2'>", 1),
                     header + "<tr><td rowspan='2'>A</td><td>90%</td></tr>" + line,
                     header + "<tr><td>A</td><td hidden>12%</td><td>77%</td></tr>" + line,
                     header.replace("Accuracy", "METHOD") + line,
                     header + line.replace("Ours", "x" * 125),
                     header + line.replace("Ours", "Ours</td><td>86%"),
                     header + "</table><table>" + line):
            with self.subTest(rows=rows):
                data = html(rows)
                self.assertFalse(table_rows(data))
                self.assertTrue(all(is_table_passage(p) for p in data))
                self.assertIn("93%", data[-1]["text"])
                self.assertNotIn("12%", " ".join(p["text"] for p in data))

    def test_pdf_positions_with_page_and_surrounding_text(self):
        parts = _isolated_parse("pdf", positioned_pdf())
        self.assertTrue(all(row[3] == "page=2" and row[1].startswith("第 2 页") for row in parts))
        self.assertEqual([row[2] for row in parts], [
            "Source text before.", "Method Dataset Accuracy", "Our model MMLU 82.4%", "Source text after."])
        bound, = table_rows(passages(parts))
        self.assertEqual(bound["headers"], ["Method", "Dataset", "Accuracy"])
        self.assertEqual(bound["cells"], ["Our model", "MMLU", "82.4%"])
        other = bound["row"] | {"locator": bound["row"]["locator"].replace("第 2 页", "第 3 页")}
        self.assertEqual(table_rows([bound["header"], other]), [])
        other = bound["row"] | {"url": bound["row"]["url"].replace("page=2", "page=3")}
        self.assertEqual(table_rows([bound["header"], other]), [])

    def test_pdf_requires_unambiguous_spacing_and_matching_layout(self):
        for sep in ("\t", "|", " | ", "      "):
            table = f"Model{sep}Dataset{sep}Accuracy\nOurs{sep}MMLU{sep}92%"
            content = _Passages()
            _pdf_page(content, 1, Mock(extract_text=Mock(return_value=table)))
            row, = table_rows(passages(content.parts))
            self.assertEqual(row["cells"], ["Ours", "MMLU", "92%"])
        for layout in ("Model Dataset Accuracy\nOurs MMLU 92%",
                       "Model    Dataset    Accuracy\nOurs     MMLU       95%",
                       "Model    Dataset    Accuracy\nOurs     92%        MMLU", ValueError("bad layout")):
            text = "Model Dataset Accuracy\nOurs MMLU 92%"
            content = _Passages()
            _pdf_page(content, 1, Mock(extract_text=Mock(side_effect=[text, layout])))
            self.assertFalse(table_rows(passages(content.parts)))
            self.assertEqual(content.parts[0][2], text.replace("\n", " "))

    def test_pdf_misalignment_and_page_break_end_a_table(self):
        content = _Passages()
        for no, text in enumerate(("Method       Accuracy\nX  81%", "Our method   89%"), 1):
            _pdf_page(content, no, Mock(extract_text=Mock(return_value=text)))
        self.assertFalse(table_rows(passages(content.parts)))
        self.assertTrue(content.parts[-1][2].endswith("89%"))
