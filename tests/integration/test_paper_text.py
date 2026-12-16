"""Local arXiv fixtures. No external sites, API keys or persistent data."""
import asyncio
import gzip
from io import BytesIO
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.ingestion.catalog import ARXIV_SOURCE, make_article
from app.ingestion.paper_text import CHUNK_SIZE, PaperError, fetch_paper, paper_info, read_passages, search_passages
from app.storage.store import Store


HTML = """<nav><p>Not in the paper</p></nav>
<article class="ltx_document">
 <section id="S1"><h2>1 <em>Methods</em></h2>
  <div id="S1.p1" class="ltx_para"><p>We used <strong>ArgonFlux</strong> <math alttext="k=7"><mi>k</mi></math>.</p></div>
  <p id="S1.p2.1">This second paragraph includes ArgonFlux.</p>
  <aside><p>Related papers</p></aside>
  <script>invisible()</script>
 </section>
 <section id="S2"><h2>Results</h2><p>评估结果显示隐式微分有效。</p></section>
</article>"""


def generated_pdf():
    stream = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(400, 400)
    page = writer.add_blank_page(400, 400)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
    })
    content = DecodedStreamObject()
    content.set_data(b"BT /F1 12 Tf 20 300 Td (ArgonFlux in the second page) Tj ET")
    page[NameObject("/Contents")] = content
    writer.write(stream)
    return stream.getvalue()


class PaperTextTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "paper.sqlite3")
        self.article_id = self.revise(2)
        self.requests = []

    def revise(self, version):
        record = make_article(ARXIV_SOURCE, "Plasma model", "Short abstract.",
                              f"https://arxiv.org/abs/2611.12345v{version}", "2026-11-22")
        self.store.refresh_report([({"key": "arxiv", "state": "ok"}, [record])], 0, "test")
        return record["id"]

    def fetch(self, handler, article_id=None):
        def receive(request):
            self.requests.append(str(request.url))
            return handler(request)

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(receive), follow_redirects=True) as client:
                return await fetch_paper(self.store, client, article_id or self.article_id)
        return asyncio.run(run())

    def test_section_links_pagination_cache_and_scoped_fulltext(self):
        result = self.fetch(lambda _: httpx.Response(200, text=HTML))
        self.assertEqual((result["revision"], result["format"], result["chunks"]), (2, "html", 3))
        self.assertEqual(result, self.fetch(lambda _: self.fail("unexpected network on cache hit")))
        self.assertEqual(self.requests, ["https://arxiv.org/html/2611.12345v2"])
        with self.store.connection() as db:
            first, = read_passages(db, self.article_id, limit=1)
            self.assertEqual(first["text"], "We used ArgonFlux k=7.")
            self.assertEqual(first["section"], "1 Methods")
            self.assertTrue(first["url"].endswith("#S1.p1"))
            second, = read_passages(db, self.article_id, offset=1, limit=1)
            self.assertTrue(second["url"].endswith("#S1.p2.1"))
            self.assertEqual(len(search_passages(db, "ArgonFlux", scope="a.demo=?", args=[0], limit=5)), 1)
        self.assertFalse(self.store.find(demo=None, query="ArgonFlux", saved=True))
        self.assertFalse(self.store.find(demo=True, query="ArgonFlux"))
        self.assertFalse(self.store.find(demo=False, query="ArgonFlux", after="2026-12-01"))
        self.store.bookmark(self.article_id, True)
        row, = Store(self.store.path, read_only=True).find(demo=None, query="隐式微分", saved=True)
        self.assertEqual(row["passage"]["section"], "Results")
        self.assertEqual(row["paper"]["chunks"], 3)
        self.assertEqual(row["summary"], "Short abstract.")

    def test_generic_paper_boilerplate_does_not_count_as_a_body_hit(self):
        html = "<article><p>This paper presents ArgonFlux research.</p></article>"
        self.fetch(lambda _: httpx.Response(200, text=html))
        for query in ("Which paper mentions ColdPlasma?", "有没有研究 ColdPlasma 的论文"):
            self.assertEqual(self.store.find(demo=False, query=query), [])
        self.assertEqual(len(self.store.find(demo=False, query="哪篇论文提到 ArgonFlux")), 1)

    def test_pdf_fallback_retains_original_page_number(self):
        response = generated_pdf()
        info = self.fetch(lambda req: httpx.Response(404) if "/html/" in req.url.path
                          else httpx.Response(200, content=response))
        self.assertEqual(info["format"], "pdf")
        article, = self.store.find(demo=False, query="ArgonFlux")
        self.assertEqual(article["passage"]["url"], "https://arxiv.org/pdf/2611.12345v2#page=2")
        self.assertIn("第 2 页", article["passage"]["locator"])

    def test_html_table_rows_keep_cells_separate_and_skip_bibliography(self):
        html = """<article><h2>Benchmarks</h2><table id="T1">
            <tr><th>Method</th><th>Recall</th></tr>
            <tr id="T1.r1"><td><p>ArgonFlux</p></td><td>81.5%</td></tr></table>
            <section class="ltx_bibliography"><li>Bibliography only</li></section></article>"""
        self.fetch(lambda _: httpx.Response(200, text=html))
        with self.store.connection() as db:
            labels, row = read_passages(db, self.article_id)
        self.assertEqual(labels["text"], "Method Recall")
        self.assertEqual(row["text"], "ArgonFlux 81.5%")
        self.assertTrue(row["url"].endswith("#T1.r1"))

    def test_changed_version_invalidates_body_and_rejects_late_response(self):
        self.fetch(lambda _: httpx.Response(200, text=HTML))
        self.revise(3)
        with self.store.connection() as db:
            self.assertIsNone(paper_info(db, self.article_id))
            self.assertEqual(db.execute("SELECT count(*) FROM paper_search").fetchone()[0], 0)

        def outdated(_):
            self.revise(4)
            return httpx.Response(200, text=HTML)

        with self.assertRaises(PaperError) as error:
            self.fetch(outdated)
        self.assertEqual(error.exception.status_code, 409)
        self.assertFalse(self.store.find(demo=False, query="ArgonFlux"))

    def test_file_bounds_invalid_content_and_restricted_origin(self):
        with self.assertRaises(PaperError) as error:
            self.fetch(lambda _: self.fail("must not fetch arbitrary input"), "https://example.org/a")
        self.assertEqual(error.exception.status_code, 404)
        with self.assertRaises(PaperError):
            self.fetch(lambda _: httpx.Response(302, headers={"Location": "https://example.org/plain"}))
        self.assertEqual(self.requests, ["https://arxiv.org/html/2611.12345v2", "https://arxiv.org/pdf/2611.12345v2"])
        with patch("app.ingestion.paper_text.MAX_BYTES", 5), self.assertRaises(PaperError) as error:
            self.fetch(lambda _: httpx.Response(200, text=HTML))
        self.assertEqual(error.exception.status_code, 413)
        with self.assertRaises(PaperError) as error:
            self.fetch(lambda _: httpx.Response(200, text="<p>Error page</p>"))
        self.assertEqual(error.exception.status_code, 422)
        with patch("app.ingestion.paper_text.subprocess.run", side_effect=subprocess.TimeoutExpired("reader", 15)), \
                self.assertRaises(PaperError) as error:
            self.fetch(lambda _: httpx.Response(200, text=HTML))
        self.assertEqual(error.exception.status_code, 503)
        with self.store.connection() as db:
            self.assertIsNone(paper_info(db, self.article_id))

    def test_long_paragraph_is_split_without_losing_the_tail(self):
        body = "Methods. " * 280 + "Terminalmarker"
        self.fetch(lambda _: httpx.Response(200, text=f'<article><p id="P1">{body}</p></article>'))
        with self.store.connection() as db:
            rows = read_passages(db, self.article_id)
        self.assertGreater(len(rows), 1)
        self.assertTrue(all(len(row["text"]) <= CHUNK_SIZE and row["url"].endswith("#P1") for row in rows))
        self.assertEqual(" ".join(row["text"] for row in rows), body)

    def test_decompressed_html_limit_is_enforced(self):
        body = gzip.compress(b"<article><p>" + b"a" * 2000 + b"</p></article>")
        self.assertLess(len(body), 100)
        with patch("app.ingestion.paper_text.MAX_BYTES", 100), self.assertRaises(PaperError) as error:
            self.fetch(lambda _: httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=body))
        self.assertEqual(error.exception.status_code, 413)
        with self.store.connection() as db:
            self.assertIsNone(paper_info(db, self.article_id))
