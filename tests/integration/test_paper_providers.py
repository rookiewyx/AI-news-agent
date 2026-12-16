"""Mocked public-provider protocols. Never access real services or local credentials."""
import json
import unittest
from unittest.mock import patch

import httpx

from app.ingestion.paper_providers import search_provider


def feed(*ids):
    entries = "".join(f"""
    <entry>
      <id>http://arxiv.org/abs/{paper_id}</id>
      <title>Example {paper_id}</title><summary>A public abstract.</summary>
      <published>2025-05-14T08:01:00Z</published><updated>2026-01-15T08:02:00Z</updated>
      <author><name>Fixture Author</name></author>
      <category term="cs.IR"/><category term="cs.CL"/>
      <arxiv:doi>10.1234/MixedCase</arxiv:doi>
    </entry>""" for paper_id in ids)
    return f"""<feed xmlns="http://www.w3.org/2005/Atom"
                     xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/"
                     xmlns:arxiv="http://arxiv.org/schemas/atom">
      <opensearch:totalResults>50</opensearch:totalResults>{entries}</feed>"""


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict("os.environ", {"OPENALEX_API_KEY": ""}))
        self.requests = []
        self.response = httpx.Response(200, json={})

        def respond(request):
            self.requests.append(request)
            if isinstance(self.response, Exception):
                raise self.response
            return self.response

        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.MockTransport(respond), follow_redirects=True))

    async def fetch(self, provider, query="agent memory", *, page=1, limit=10, categories=(), ids=None):
        return await search_provider(self.client, provider, query, page=page, limit=limit,
                                     categories=list(categories), arxiv_ids=ids)

    async def test_arxiv_relevance_and_date_only_requests(self):
        self.response = httpx.Response(200, text=feed("2505.12345v3"))
        status, rows = await self.fetch("arxiv", categories=["cs.CL", "cs.IR"], page=2)
        url = self.requests[0].url
        self.assertEqual((url.scheme, url.host, url.path), ("https", "export.arxiv.org", "/api/query"))
        self.assertEqual(dict(url.params), {
            "search_query": 'all:"agent" AND all:"memory" AND (cat:cs.CL OR cat:cs.IR)',
            "start": "10", "max_results": "10", "sortBy": "relevance", "sortOrder": "descending",
        })
        self.assertEqual((status["state"], status["count"], status["has_more"]), ("ok", 1, True))
        row, = rows
        self.assertEqual(row["published_at"], "2025-05-14T08:01:00+00:00")
        self.assertEqual(row["updated_at"], "2026-01-15T08:02:00+00:00")
        self.assertEqual(row["url"], "https://arxiv.org/abs/2505.12345")
        self.assertEqual((row["revision"], row["category"]), (3, "papers"))
        self.assertEqual(row["paper"], {
            "arxiv_id": "2505.12345", "authors": ["Fixture Author"], "doi": "10.1234/mixedcase",
            "categories": ["cs.IR", "cs.CL"], "year": 2025, "source_url": "https://arxiv.org/abs/2505.12345v3",
        })
        await self.fetch("arxiv", query="", categories=["cs.SE"])
        self.assertEqual(self.requests[-1].url.params["sortBy"], "submittedDate")

    async def test_backfill_restricts_ids_and_preserves_first_publication(self):
        self.response = httpx.Response(200, text=feed("2505.12345v3", "2505.12346v1"))
        status, rows = await self.fetch("arxiv", query="", ids=["2505.12345", "2505.12347"])
        params = self.requests[0].url.params
        self.assertNotIn("search_query", params)
        self.assertEqual(params["id_list"], "2505.12345,2505.12347")
        self.assertEqual([r["paper"]["arxiv_id"] for r in rows], ["2505.12345"])
        self.assertEqual(rows[0]["published_at"], "2025-05-14T08:01:00+00:00")
        self.assertFalse(status["has_more"])

    async def test_openalex_public_page_and_metadata(self):
        self.response = httpx.Response(200, json={"meta": {"count": 4}, "results": [
            {"id": "https://openalex.org/W123", "display_name": "Example",
             "doi": "https://doi.org/10.48550/arXiv.2505.12345", "publication_year": 2025,
             "publication_date": "2025-05-14", "cited_by_count": 0,
             "abstract_inverted_index": {"work": [1, 3], "The": [0], "can": [2], "skip": [-1, 10**20]},
             "authorships": [{"author": {"display_name": "Fixture Author"}}],
             "primary_location": {"source": {"display_name": "Example venue"}}},
            {"id": "https://openalex.org/W456", "title": "Withdrawn", "is_retracted": True},
        ]})
        status, rows = await self.fetch("openalex", limit=2, page=2)
        request = self.requests[0]
        self.assertEqual((request.url.host, request.url.path), ("api.openalex.org", "/works"))
        self.assertNotIn("authorization", request.headers)
        self.assertEqual(request.url.params["per_page"], "2")
        self.assertEqual(request.url.params["page"], "2")
        self.assertEqual((status["state"], status["has_more"]), ("ok", False))
        row, = rows
        self.assertEqual(row["summary"], "The work can work")
        self.assertEqual(row["url"], "https://arxiv.org/abs/2505.12345")
        self.assertEqual(row["paper"], {
            "openalex_id": "W123", "arxiv_id": "2505.12345", "doi": "10.48550/arxiv.2505.12345",
            "citation_count": 0, "authors": ["Fixture Author"], "venue": "Example venue",
            "source_url": "https://openalex.org/W123", "year": 2025,
        })

    async def test_formulas_are_not_html_markup(self):
        title = "Given a<b and c>d"
        self.response = httpx.Response(200, json={"results": [
            {"id": "W31", "title": title}, {"id": "W32", "title": "<![odd[fragment]]>"}]})
        status, rows = await self.fetch("openalex")
        self.assertEqual(status["count"], 2)
        self.assertEqual(rows[0]["title"], title)

    async def test_openalex_references_preserve_order_and_distinguish_missing_from_empty(self):
        refs = ["https://openalex.org/W7", " w7 ", "W3", "W7", "A4", "https://openalexXorg/W6",
                "W5#fragment", None, {}, *[f"W{i}" for i in range(10, 120)]]
        self.response = httpx.Response(200, json={"results": [
            {"id": "W1010", "title": "References", "referenced_works": refs},
            {"id": "W1011", "title": "Empty", "referenced_works": []},
            {"id": "W1012", "title": "Unavailable"},
            {"id": "W1013", "title": "Malformed", "referenced_works": "W7"},
            {"id": "W1014", "title": "No usable IDs", "referenced_works": [None, "W1014", "invalid"]},
        ]})
        status, rows = await self.fetch("openalex")
        self.assertIn("referenced_works", self.requests[0].url.params["select"].split(","))
        self.assertEqual(status["count"], 5)
        self.assertEqual(rows[0]["paper"]["referenced_works"], ["W7", "W3"] + [f"W{i}" for i in range(10, 108)])
        self.assertEqual(rows[1]["paper"]["referenced_works"], [])
        for row in rows[2:]:
            self.assertNotIn("referenced_works", row["paper"])

    async def test_key_confined_to_openalex_authorization_and_no_redirects(self):
        self.enterContext(patch.dict("os.environ", {"OPENALEX_API_KEY": "synthetic-test-key"}))
        self.response = httpx.Response(302, headers={"Location": "https://other.invalid/"})
        for source in ("openalex", "openreview", "arxiv"):
            status, rows = await self.fetch(source)
            self.assertFalse(rows)
            self.assertEqual(status["detail"], "HTTP 302")
            self.assertNotIn("synthetic-test-key", str(status))
            self.assertNotIn("synthetic-test-key", str(self.requests[-1].url))
            self.assertNotIn("agent memory", str(status))
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.requests[0].headers["authorization"], "Bearer synthetic-test-key")
        for request in self.requests[1:]:
            self.assertNotIn("authorization", request.headers)

    async def test_openreview_paper_search_keeps_public_forums_and_explicit_status(self):
        content = {"title": {"value": "Example"}, "abstract": {"value": "Study."},
                   "authors": {"value": ["Public author"]}, "venue": {"value": "ICLR 2025"},
                   "code": {"value": "https://github.com/fixture/agent"}}
        self.response = httpx.Response(200, json={"count": 45, "notes": [
            {"id": "a-b_3", "forum": "a-b_3", "content": content, "odate": 1735689600000, "pdate": 1745689600000},
            {"id": "B", "content": content, "cdate": 1715689600000},
            {"id": "C", "forum": "B", "content": content},
            {"id": "D", "readers": ["reviewers"], "content": content},
            {"id": "E", "ddate": 1735689600000, "content": content},
        ]})
        status, rows = await self.fetch("openreview", page=2)
        url = self.requests[0].url
        self.assertEqual((url.scheme, url.host, url.path), ("https", "api2.openreview.net", "/notes/search"))
        self.assertEqual(dict(url.params), {"term": "agent memory", "source": "forum", "type": "terms",
                                            "content": "all", "group": "all", "offset": "10", "limit": "10"})
        self.assertTrue(status["has_more"])
        first, second = rows
        self.assertEqual(first["url"], "https://openreview.net/forum?id=a-b_3")
        self.assertEqual(first["paper"]["review_status"], "accepted")
        self.assertEqual(first["paper"]["code_url"], "https://github.com/fixture/agent")
        self.assertEqual(first["published_at"], "2025-01-01T00:00:00+00:00")
        self.assertIsNone(second["published_at"])
        self.assertNotIn("review_status", second["paper"])

    async def test_openreview_nonpublic_fields_and_scrubbed_records(self):
        self.response = httpx.Response(200, text=json.dumps({"notes": [
            {"id": "poison", "content": {"title": {"value": "invalid\ud800"}}},
            {"id": "valid", "content": {
                "title": {"value": "Paper"}, "venueid": {"value": "Example.org/2025/Conference"},
                "authors": {"value": ["private-name"], "readers": ["committee"]},
                "decision": {"value": "accept", "readers": ["committee"]},
                "code": {"value": "https://other.invalid/user/project"},
            }},
        ]}))
        status, rows = await self.fetch("openreview")
        self.assertEqual((status["state"], status["count"]), ("ok", 1))
        self.assertNotIn("private-name", str(rows))
        self.assertEqual(rows[0]["paper"], {
            "venue": "Example.org/2025/Conference", "source_url": "https://openreview.net/forum?id=valid",
            "openreview_id": "valid",
        })

    async def test_invalid_request_does_not_dispatch(self):
        status, rows = await self.fetch("https://other.invalid/")
        self.assertEqual((status["state"], rows), ("error", []))
        for args in ({"query": "private@example.invalid"}, {"page": 0}, {"limit": 0},
                     {"ids": ["abc"]}, {"ids": []}, {"categories": ["cs.CL OR all:1"]}):
            status, rows = await self.fetch("arxiv", **args)
            self.assertFalse(rows)
            self.assertEqual(status["state"], "error")
        self.assertFalse(self.requests)

    async def test_error_pages_timeouts_and_limits_do_not_become_empty_successes(self):
        for source, response in (
            ("openreview", httpx.Response(200, json={"searchUnavailable": True, "notes": []})),
            ("openalex", httpx.Response(200, json={"results": "invalid"})),
            ("arxiv", httpx.Response(200, text="<!DOCTYPE feed><feed/>")),
            ("arxiv", httpx.Response(200, text="<feed><entry><id>http://arxiv.org/api/errors#x</id></entry></feed>")),
            ("arxiv", httpx.ReadTimeout("do-not-log-this")),
            ("openalex", httpx.Response(429, text="do-not-log-this")),
        ):
            self.response = response
            status, rows = await self.fetch(source)
            self.assertEqual((status["state"], rows), ("error", []))
            self.assertNotIn("do-not-log-this", str(status))
        self.assertIn("429", status["detail"])
        self.response = httpx.Response(200, text=feed("2505.12345"))
        with patch("app.ingestion.paper_providers.MAX_BYTES", 5):
            self.assertIn("过大", (await self.fetch("arxiv"))[0]["detail"])
