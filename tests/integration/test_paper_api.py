"""Offline HTTP checks for the paper library, subscriptions and explicit discovery."""
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from app.api import create_app
from app.ingestion.catalog import ARXIV_SOURCE, SHANGHAI, SOURCES, make_article, parse_papers
from app.paper_api import ArxivGate
from app.storage.store import Store
from eval.evaluate_papers import measure


def entry(number="2601.00001"):
    return f"""<entry><id>http://arxiv.org/abs/{number}v3</id>
        <title>Memory recall for agents</title><summary>Comparing prompts</summary>
        <published>2026-01-02T12:00:00Z</published><updated>2026-03-02T12:00:00Z</updated>
        <author><name>Jane Liu</name></author><category term="cs.CL"/>
        <doi>10.1234/test</doi></entry>"""


def paper(i, *, published=""):
    return make_article(ARXIV_SOURCE, f"Agent paper {i}", "Early results",
                        f"https://arxiv.org/abs/2601.{i:05d}v1", published, updated="2026-02-02")


class GateTests(unittest.IsolatedAsyncioTestCase):
    async def test_spacing_and_release_on_failed_request(self):
        gate = ArxivGate()
        with patch("app.paper_api.monotonic", side_effect=[100, 100, 101, 103]), \
                patch("app.paper_api.asyncio.sleep") as sleep:
            with self.assertRaises(TimeoutError):
                async with gate:
                    raise TimeoutError
            async with gate:
                sleep.assert_awaited_once_with(2.0)


class PaperAPI(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "library.db"
        self.enterContext(patch.dict("os.environ", {"RADAR_HYBRID": "0", "RADAR_RERANK": "off",
                                                   "OPENALEX_API_KEY": "", "DEEPSEEK_API_KEY": "",
                                                   "RADAR_OTLP_ENDPOINT": ""}))
        self.requests = []
        self.handler = self.results
        app = create_app(database=self.path, scheduler=False, transport=httpx.MockTransport(self.send))
        self.client = self.enterContext(TestClient(app))
        self.workspace = app.state.workspace
        self.store = self.workspace.store

    def test_academic_supplement_is_bound_to_failed_task_and_single_use(self):
        create = self.client.post("/api/reports", json={
            "topic": "Zylophone99", "days": 0, "planner": "adaptive", "request_id": "manual-approval"})
        job = create.raise_for_status().json()["id"]
        payload = {"job": job, "step": "search-1"}
        url = "/api/papers/supplement"
        self.assertEqual(self.client.post(url, json=payload).status_code, 409)
        run = self.client.post(f"/api/reports/{job}/run").raise_for_status().json()
        self.assertEqual(run["status"], "interrupted")
        challenge = self.post("supplement", **payload)
        self.assertEqual(challenge["query"], "Zylophone99")
        self.assertEqual(self.requests, [])
        self.assertEqual(self.client.post(url, json=dict(payload, query="unrelated")).status_code, 422)
        signed = dict(payload, grant=challenge["grant"])
        result = self.post("supplement", **signed)
        self.assertTrue(result["items"])
        self.assertEqual(self.client.post(url, json=signed).status_code, 403)
        self.assertEqual(len(self.requests), 2)

    def send(self, request):
        self.requests.append(request)
        return self.handler(request)

    def results(self, request):
        if request.url.host == "export.arxiv.org":
            return httpx.Response(200, text="<feed><totalResults>250</totalResults>" + entry() + "</feed>")
        if request.url.host == "api.openalex.org":
            return httpx.Response(200, json={"results": [
                {"id": "W54", "title": "Memory Recall", "doi": "https://doi.org/10.1234/Test",
                 "cited_by_count": 52, "referenced_works": ["https://openalex.org/W55"]},
                {"id": "W55", "title": "Agent vision", "publication_date": "2025-01-02"}]})
        if request.url.host == "api2.openreview.net":
            return httpx.Response(429)
        raise AssertionError(request.url.host)

    def post(self, path, **body):
        return self.client.post("/api/papers/" + path, json=body).raise_for_status().json()

    def quality(self):
        return self.client.get("/api/papers/quality").raise_for_status().json()

    def seed(self, *records):
        with self.store.connection() as db:
            self.store._save_articles(db, records)

    def test_local_only_and_input_guards(self):
        self.assertEqual(self.quality()["total"], 0)
        self.assertEqual(self.post("browse", query="mail@example.org")["items"], [])
        self.assertEqual(self.post("backfill")["requested"], 0)
        for body in ({"query": "mail@example.org"}, {"query": "agents", "providers": ["arxiv"] * 2},
                     {"query": "ai", "categories": ["cs.XY"]}, {"query": "ai", "limit": 21},
                     {"query": "ai", "url": "https://invalid.org"}, {"query": "ai", "page": 11}):
            self.assertEqual(self.client.post("/api/papers/search", json=body).status_code, 422)
        for codes in ([], ["cs.AI", "cs.AI"], ["cs.XY"]):
            self.assertEqual(self.client.put("/api/papers/subscriptions", json={"categories": codes}).status_code, 422)
        self.assertEqual(self.client.post("/api/papers/search", json={"query": "ai"},
                                          headers={"origin": "https://other.invalid"}).status_code, 403)
        self.client.portal.call(self.workspace.refresh_lock.acquire)
        try:
            self.assertEqual(self.client.post("/api/papers/search", json={"query": "ai"}).status_code, 409)
        finally:
            self.client.portal.call(self.workspace.refresh_lock.release)
        self.assertFalse(self.requests)

    def test_critic_local_links_enforce_scope_and_do_not_fetch(self):
        from app.tools.research_tools import RetrievalScope
        from app.workflow.research_team import _linked

        items = self.post("search", query="memory", providers=["openalex"])["items"]
        seed = next(row for row in items if row["academic"]["openalex_id"] == "W54")
        self.requests.clear()
        selected = _linked(self.store, [seed], RetrievalScope(), "Agent")
        self.assertEqual([r["title"] for r in selected], ["Agent vision"])
        for scope in (RetrievalScope(saved=True), RetrievalScope(after="2026-01-01"), RetrievalScope(demo=True)):
            self.assertEqual(_linked(self.store, [seed], scope, "Agent"), [])
        self.assertEqual(_linked(self.store, [seed], RetrievalScope(), "Missing99"), [])
        self.assertEqual(self.requests, [])

    def test_outbound_logs_and_local_target_metrics(self):
        with self.assertLogs("httpx", "INFO") as captured:
            self.post("search", query="queryCanary", providers=["arxiv", "openalex", "openreview"])
        events = " ".join(captured.output)
        self.assertIn("api.openalex.org/works", events)
        self.assertNotIn("queryCanary", events)
        self.assertNotIn("queryCanary", str(self.store.runs()))
        before = self.path.read_bytes()
        targets = [{"query": "memory", "arxiv_id": "2601.00001"}, {"query": "tools", "openalex_id": "W23"}]
        self.assertEqual(measure(Store(self.path, read_only=True), targets), {"targets": 2, "covered": 1, "hit_at_5": 1})
        self.assertEqual(self.path.read_bytes(), before)

    def test_manual_and_scheduled_share_subscriptions_and_all_announcements(self):
        def feed(request):
            if request.url.host == "rss.arxiv.org":
                self.assertEqual(request.url.path, "/rss/cs.CL")
                if request.headers.get("if-none-match") == "v1":
                    return httpx.Response(304)
                items = "".join(f"""<item><title>Demo {i}</title><creator>J Liu, K Jin</creator>
                  <link>https://arxiv.org/abs/2601.{i:05d}</link><category>cs.CL</category></item>"""
                                for i in range(40))
                return httpx.Response(200, text=f"<rss>{items}</rss>", headers={"etag": "v1"})
            if request.url.path == "/api/daily_papers":
                return httpx.Response(200, json=[{"paper": {"id": f"2601.{i:05d}", "title": f"Demo {i}"}}
                                                 for i in range(38)])
            return httpx.Response(200, text="<rss/>")
        self.handler = feed
        self.assertEqual(self.quality()["subscriptions"], ["cs.AI"])
        self.client.put("/api/papers/subscriptions", json={"categories": ["cs.CL"]}).raise_for_status()
        self.assertEqual([s.key for s in Store(self.path).sources() if "arxiv" in s.key], ["arxiv-cs.CL"])
        state = self.client.get("/api/state").json()
        self.assertIn("arxiv-cs.CL", [s["key"] for s in state["sources"]])
        self.assertEqual(self.client.post("/api/refresh").raise_for_status().json()["added"], 40)
        got = self.quality()
        self.assertEqual((got["total"], got["overlap"], got["with_authors"]), (40, 38, 40))
        self.assertEqual(got["last_import"]["duplicates"], 38)
        self.workspace.arxiv_gate._next = 0
        tomorrow = (datetime.now(SHANGHAI) + timedelta(days=1)).replace(hour=15)
        self.client.portal.call(self.workspace.scheduled_refresh, tomorrow)
        calls = [r for r in self.requests if r.url.host == "rss.arxiv.org"]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1].headers["if-none-match"], "v1")
        self.assertEqual(self.quality()["last_import"]["duplicates"], 0)

    def test_daily_feed_malformed_metadata_cannot_break_valid_records(self):
        source = next(s for s in SOURCES if s.key == "hf-papers")
        payload = br"""[{"paper":{"id":"2601.00001","title":"\ud800"}},
                        {"paper":{"id":"2601.00002","authors":9,"title":"a<b and c>d","githubRepo":"https://bad.invalid"}},
                        {"paper":{"id":"2601.00003","title":"Valid","githubRepo":"https://github.com/a/b"}}]"""
        formula, valid = parse_papers(payload, source)
        self.assertEqual(formula["title"], "a<b and c>d")
        self.assertFalse(formula["paper"]["code_url"])
        self.assertEqual(valid["paper"]["code_url"], "https://github.com/a/b")
        self.seed(formula, valid)
        self.assertEqual(self.quality()["total"], 2)

    def test_partial_failure_keeps_metadata_and_does_not_change_refresh(self):
        params = dict(query="memory recall", providers=["arxiv", "openalex", "openreview"])
        data = self.post("search", **params)
        self.assertEqual((data["added"], data["matched"], data["duplicates"]), (2, 2, 1))
        self.assertIn("429", data["sources"][-1]["detail"])
        self.assertTrue(data["has_more"])
        first, second = data["items"]
        info = first["academic"]
        self.assertEqual(info["sources"], ["OpenAlex", "arXiv API"])
        self.assertEqual(len(info["links"]), 2)
        self.assertEqual((info["doi"], info["arxiv_id"], info["citation_count"]), ("10.1234/test", "2601.00001", 52))
        self.assertEqual([x["id"] for x in info["related"]], [second["id"]])
        self.assertIn("标题包含检索词", first["reasons"])
        self.assertGreater(first["score"], second["score"])
        self.assertEqual(self.quality()["today_added"], 2)
        self.assertIsNone(self.store.read("refresh"))
        self.assertFalse(self.store.validators())
        self.workspace.arxiv_gate._next = 0
        replay = self.post("search", **params, page=10)
        self.assertFalse(replay["has_more"])
        self.assertEqual((replay["added"], replay["updated"]), (0, 0))
        for key in (first["id"], "W54", "2601.00001", "10.1234/TEST", "Jane Liu"):
            match, = self.post("browse", query=key)["items"]
            self.assertEqual(match["id"], first["id"])
            self.assertIn("作者匹配检索词" if key == "Jane Liu" else "论文编号匹配", match["reasons"])
        self.assertEqual(len(self.requests), 6)

    def test_backfill_is_date_only_and_preserves_bookmark_and_cached_text(self):
        old = paper(1)
        self.seed(old)
        key = old["id"]
        self.client.put(f"/api/bookmarks/{key}", json={"saved": True}).raise_for_status()
        self.handler = lambda _: httpx.Response(200, text="<article><p>Proof of memory recall.</p></article>")
        for _ in range(2):
            self.client.post(f"/api/articles/{key}/fulltext").raise_for_status()
        self.assertEqual(self.quality()["parse"], {"attempts": 1, "successes": 1})
        self.handler = self.results
        data = self.post("backfill")
        self.assertEqual(self.requests[-1].url.params["id_list"], "2601.00001")
        self.assertNotIn("search_query", self.requests[-1].url.params)
        self.assertEqual((data["filled"], data["added"]), (1, 0))
        row, = data["items"]
        for field in ("id", "title", "summary", "revision", "updated_at"):
            self.assertEqual(row[field], old[field])
        self.assertEqual(row["academic"]["year"], 2026)
        self.assertTrue(row["saved"] and row["paper"]["chunks"])
        self.assertEqual(self.quality()["with_fulltext"], 1)
        self.assertEqual(self.post("backfill")["requested"], 0)
        self.assertEqual(len(self.requests), 2)

    def test_missing_ids_rotate_and_do_not_import_unrequested_papers(self):
        self.seed(*(paper(i) for i in range(2, 24)))
        for expected in ("2601.00002", "2601.00022"):
            self.workspace.arxiv_gate._next = 0
            result = self.post("backfill")
            self.assertEqual((result["requested"], result["filled"]), (20, 0))
            self.assertEqual(self.requests[-1].url.params["id_list"].split(",")[0], expected)
        self.assertEqual(self.quality()["total"], 22)

    def test_relevance_and_recency_page_after_scoring(self):
        self.seed(*(paper(i) for i in range(8)),
                  make_article(ARXIV_SOURCE, "Early results", "Agent", "https://arxiv.org/abs/2101.10432", "2021-01-01"))
        first = self.post("browse", query="early results", limit=4)
        self.assertEqual(first["items"][0]["title"], "Early results")
        self.assertTrue(first["has_more"])
        rest = self.post("browse", query="early results", offset=4)
        self.assertEqual(len({r["id"] for r in first["items"] + rest["items"]}), 9)
        self.assertFalse(rest["has_more"])
        recent = self.post("browse", sort="recent", query="early results", limit=1)
        self.assertNotEqual(recent["items"][0]["title"], "Early results")
        self.assertFalse(self.requests)
