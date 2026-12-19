"""Repeatable API, source, retrieval, and tool-calling checks."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from app.ingestion.catalog import ARXIV_SOURCE, FEED_ITEM_LIMIT, SHANGHAI, SOURCES, make_article
from app.storage.store import Store
from main import create_app
from tests.fixtures.models import local_model, request_prompt, text_reply


class RadarTests(unittest.TestCase):
    def setUp(self):
        self.files = tempfile.TemporaryDirectory()
        self.addCleanup(self.files.cleanup)
        self.db = Path(self.files.name) / "test.sqlite3"
        self.config = patch.dict("os.environ", {"DEEPSEEK_API_KEY": ""})
        self.config.start()
        self.addCleanup(self.config.stop)

    def client(self, handler=None):
        transport = httpx.MockTransport(handler) if handler else None
        return TestClient(create_app(database=self.db, transport=transport, scheduler=False))

    def test_offline_routes_and_preferences_survive_restart(self):
        with self.client() as client:
            response = client.get("/")
            self.assertEqual(response.status_code, 200)
            self.assertIn("前沿雷达", response.text)
            script = client.get("/app.js")
            self.assertEqual(script.status_code, 200)
            self.assertIn("text/javascript", script.headers["content-type"])
            self.assertTrue(client.get("/api/state").json()["demo"])
            papers = client.get("/api/articles", params={"category": "papers"}).json()
            self.assertEqual(len(papers), 2)
            first = papers[0]["id"]
            self.assertEqual(client.put(f"/api/bookmarks/{first}", json={"saved": True}).status_code, 200)
            payload = {"topics": ["RAG"], "schedule": True, "time": "09:10"}
            self.assertEqual(client.put("/api/preferences", json=payload).json(), payload)
            self.assertEqual(client.put("/api/preferences", json={**payload, "time": "25:33"}).status_code, 422)
            self.assertEqual(client.post("/api/refresh", headers={"Origin": "https://other.example"}).status_code, 403)
            self.assertIn("attachment", client.get("/api/digest.md").headers["content-disposition"])
            self.assertIn("历史样例", client.get("/api/digest.md").text)
        with self.client() as client:
            self.assertEqual(client.get("/api/articles?saved=true").json()[0]["id"], first)
            self.assertEqual(client.get("/api/state").json()["preferences"]["time"], "09:10")

    def test_partial_failure_retry_and_idempotency(self):
        stamp = datetime.now(timezone.utc).isoformat()
        failure_calls = []

        def handler(request):
            host = request.url.host
            if host == "deepmind.google":
                failure_calls.append(host)
                return httpx.Response(503)
            if request.url.path == "/api/daily_papers":
                return httpx.Response(200, json=[{"paper": {
                    "id": "2611.12345", "title": "A practical RAG benchmark", "summary": "Evaluation methodology.",
                    "publishedAt": stamp,
                }}])
            if host == "github.com":
                return httpx.Response(200, text=f"""<feed xmlns="http://www.w3.org/2005/Atom">
                    <entry><title>Agent graph release</title><summary>Durable workflow.</summary><updated>{stamp}</updated>
                    <link href="https://github.com/example/radar/releases/tag/v1"/></entry></feed>""")
            rss = f"""<rss version="2.0"><channel><item><title>Practical RAG benchmark preprint</title>
                 <link>https://arxiv.org/abs/2611.12345v2</link><description>RAG methods.</description>
                 <pubDate>{stamp}</pubDate></item></channel></rss>"""
            return httpx.Response(200, text=rss if host == "rss.arxiv.org" else "<rss><channel/></rss>")

        with self.client(handler) as client:
            first = client.post("/api/refresh").json()
            self.assertEqual(first["successful"], 5)
            self.assertEqual(first["added"], 2)
            self.assertEqual(first["updated"], 0)
            self.assertEqual(len(failure_calls), 2)
            self.assertFalse(client.get("/api/state").json()["demo"])
            self.assertEqual(client.get("/api/state").json()["digest"]["count"], 2)
            rag = client.get("/api/articles", params={"q": "检索评测", "category": "papers"}).json()
            self.assertEqual([row["url"] for row in rag], ["https://arxiv.org/abs/2611.12345"])
            repeated = client.post("/api/refresh").json()
            self.assertEqual((repeated["added"], repeated["updated"]), (0, 0))
            self.assertEqual(client.get("/api/runs").json()[0]["kind"], "refresh")

    def test_local_evidence_and_unknown_query(self):
        with self.client() as client:
            data = client.post("/api/assistant", json={"question": "本周有哪些新论文"}).json()
            self.assertEqual(data["mode"], "本地检索")
            self.assertGreaterEqual(len(data["evidence"]), 1)
            self.assertIn("历史样例", data["answer"])
            self.assertEqual(data["trace"][-1]["node"], "引用校验")
            unknown = client.post("/api/assistant", json={"question": "独角兽收藏测试材料"}).json()
            self.assertEqual(unknown["evidence"], [])
            general = client.post("/api/assistant", json={"question": "制定学习计划", "mode": "general"}).json()
            self.assertIn("DEEPSEEK_API_KEY", general["answer"])

    def test_schedule_retries_only_failed_sources_across_restart(self):
        attempts = []
        failure = True
        scheduled = datetime(2026, 11, 22, 8, tzinfo=SHANGHAI)

        def handler(request):
            attempts.append(str(request.url))
            if request.url == ARXIV_SOURCE.url and failure:
                return httpx.Response(404)
            if request.url.host == "api-docs.deepseek.com":
                return httpx.Response(200, text="<h2>时间: 2026-01-02</h2><h3>DeepSeek-V3</h3><p>发布</p>")
            if request.url.host == "platform.claude.com":
                return httpx.Response(200, text="### January 2, 2026\n* We’ve launched **Claude Sonnet 4**.")
            if request.url.path == "/api/models":
                org = request.url.params["author"]
                return httpx.Response(200, json=[{"id": f"{org}/Model-{org}", "private": False,
                                                  "createdAt": "2026-01-02T00:00:00Z"}])
            if request.url.path == "/api/daily_papers":
                return httpx.Response(200, json=[])
            return httpx.Response(200, text="<rss><channel/></rss>")

        with self.client(handler) as client:
            workspace = client.app.state.workspace
            client.portal.call(workspace.scheduled_refresh, scheduled - timedelta(seconds=1))
            self.assertFalse(attempts)
            client.portal.call(workspace.scheduled_refresh, scheduled)
            self.assertCountEqual(attempts, [source.url for source in SOURCES])
            state = client.get("/api/state").json()
            self.assertEqual(state["refresh"]["successful"], len(SOURCES) - 1)
            arxiv = next(source for source in state["sources"] if source["key"] == "arxiv")
            self.assertEqual(arxiv["retry_at"], (scheduled + timedelta(minutes=5)).isoformat())

        failure = False
        attempts.clear()
        with self.client(handler) as client:
            workspace = client.app.state.workspace
            client.portal.call(workspace.scheduled_refresh, scheduled + timedelta(minutes=4))
            self.assertFalse(attempts)
            client.portal.call(workspace.scheduled_refresh, scheduled + timedelta(minutes=5))
            self.assertEqual(attempts, [ARXIV_SOURCE.url])
            state = client.get("/api/state").json()
            self.assertEqual(len(state["refresh"]["sources"]), 1)
            self.assertEqual(len(state["sources"]), len(SOURCES))
            self.assertTrue(all(row["state"] == "ok" and row["last_success_at"] for row in state["sources"]))
            client.portal.call(workspace.scheduled_refresh, scheduled + timedelta(hours=1))
            self.assertEqual(attempts, [ARXIV_SOURCE.url])

    def test_all_sources_failure_retries_then_resets_the_next_day(self):
        attempts = []
        scheduled = datetime(2026, 11, 22, 8, tzinfo=SHANGHAI)

        def handler(request):
            attempts.append(str(request.url))
            return httpx.Response(404)

        with self.client(handler) as client:
            workspace = client.app.state.workspace
            for minute, batches in ((0, 1), (4, 1), (5, 2), (34, 2), (35, 3), (120, 3)):
                with self.subTest(minute=minute):
                    client.portal.call(workspace.scheduled_refresh, scheduled + timedelta(minutes=minute))
                    self.assertEqual(len(attempts), batches * len(SOURCES))
            self.assertTrue(all(row["retry_at"] is None for row in client.get("/api/state").json()["sources"]))
            client.portal.call(workspace.scheduled_refresh, scheduled + timedelta(days=1))
            self.assertEqual(len(attempts), 4 * len(SOURCES))

    def test_arxiv_rss_revision_updates_search_and_preserves_bookmark(self):
        revision = 1
        other_items = "".join(
            f"<item><title>Other paper {i}</title><link>https://arxiv.org/abs/2611.{20000+i}</link></item>"
            for i in range(FEED_ITEM_LIMIT)
        )

        def handler(request):
            if request.url != ARXIV_SOURCE.url:
                return httpx.Response(404)
            updated = revision > 1
            announcement = "replace-cross" if updated else "new"
            day = "22" if updated else "21"
            summary = "Spectral comparisons in the revised evaluation." if updated else "Thermal baseline in the first evaluation."
            return httpx.Response(200, text=f"""<rss xmlns:arxiv="https://arxiv.org/schemas/atom"><channel>
                {other_items if updated else ""}
                <item><title>Example research paper</title><link>https://arxiv.org/abs/2611.12345</link>
                <guid isPermaLink="false">oai:arXiv.org:2611.12345v{revision}</guid>
                <description>arXiv:2611.12345v{revision} Announce Type: {announcement} Abstract: {summary}</description>
                <arxiv:announce_type>{announcement}</arxiv:announce_type><pubDate>2026-11-{day}T05:00:00Z</pubDate></item>
                </channel></rss>""")

        with self.client(handler) as client:
            self.assertEqual(client.post("/api/refresh").json()["added"], 1)
            original = client.get("/api/articles").json()[0]
            client.put(f"/api/bookmarks/{original['id']}", json={"saved": True}).raise_for_status()
            revision = 2
            self.assertEqual(client.post("/api/refresh").json()["updated"], 1)
            article, = client.get("/api/articles?q=Spectral").json()
            self.assertEqual(article["id"], original["id"])
            self.assertEqual(article["published_at"], original["published_at"])
            self.assertEqual(article["updated_at"], "2026-11-22T05:00:00+00:00")
            self.assertEqual(article["revision"], 2)
            self.assertTrue(article["saved"])
            self.assertEqual(client.get("/api/articles?q=Thermal").json(), [])
            revision = 1
            self.assertEqual(client.post("/api/refresh").json()["updated"], 0)
            self.assertEqual(client.get("/api/articles?saved=true").json(), [article])

    def test_store_migrates_existing_articles_and_refresh_state(self):
        row = make_article(ARXIV_SOURCE, "Existing paper", "Indexed old abstract.",
                           "https://arxiv.org/abs/2611.34120", "2026-11-21")
        checked = datetime(2026, 11, 22, 8, tzinfo=SHANGHAI)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript("""
                CREATE TABLE articles (
                    id TEXT PRIMARY KEY, title_key TEXT NOT NULL, title TEXT NOT NULL, summary TEXT NOT NULL,
                    url TEXT NOT NULL, published_at TEXT, source TEXT NOT NULL, category TEXT NOT NULL,
                    topics TEXT NOT NULL, demo INTEGER NOT NULL, UNIQUE(demo, title_key)
                );
                CREATE VIRTUAL TABLE article_search USING fts5(id UNINDEXED, title, summary, topics);
                CREATE TABLE bookmarks (article_id TEXT PRIMARY KEY REFERENCES articles(id));
                CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            db.execute("""INSERT INTO articles VALUES (:id, :title_key, :title, :summary,
                       :url, :published_at, :source, :category, '[]', 0)""", row)
            db.execute("INSERT INTO bookmarks VALUES (?)", (row["id"],))
            db.execute("INSERT INTO article_search VALUES (:id, :title, :summary, '')", row)
            report = {"time": checked.isoformat(), "sources": [
                {"key": ARXIV_SOURCE.key, "state": "ok", "count": 1,
                 "name": ARXIV_SOURCE.name, "url": ARXIV_SOURCE.url, "detail": ""},
            ]}
            db.execute("INSERT INTO kv VALUES ('refresh', ?)", (json.dumps(report),))

        store = Store(self.db)
        article, = store.find(demo=None, saved=True, query="Indexed")
        self.assertEqual(article["revision"], 0)
        self.assertIsNone(article["updated_at"])
        self.assertEqual(article["id"], row["id"])
        self.assertNotIn(ARXIV_SOURCE, store.due_sources(checked + timedelta(hours=1)))
        self.assertEqual(len(store.state()["sources"]), len(SOURCES))

    def test_today_does_not_use_yesterdays_live_evidence(self):
        midnight = datetime.now(SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0)
        yesterday = (midnight - timedelta(minutes=1)).isoformat()

        def handler(request):
            if request.url.host == "openai.com":
                return httpx.Response(200, text=f"""<rss><channel><item>
                    <title>Introducing an example model</title><link>https://openai.com/example/</link>
                    <pubDate>{yesterday}</pubDate></item></channel></rss>""")
            return httpx.Response(404)

        with self.client(handler) as client:
            self.assertEqual(client.post("/api/refresh").json()["added"], 1)
            self.assertEqual(client.get("/api/state").json()["digest"]["period"], "近 7 天")
            answer = client.post("/api/assistant", json={"question": "今天的模型发布"}).json()
            self.assertEqual(answer["evidence"], [])

    def test_research_falls_back_on_fabricated_quotes_and_rejected_or_invalid_verdicts(self):
        for condition, verdict in (
            ("fabricated_quote", None),
            ("unsupported_claim", '{"supported":[false]}'),
            ("malformed_verdict", '{"supported":["true"]}'),
        ):
            with self.subTest(condition=condition):
                requests = []

                def handler(_path, body):
                    requests.append(body)
                    prompt = request_prompt(body)
                    if "request" in prompt:
                        evidence = prompt["request"]["local_evidence"][0]
                        quote = "一段不存在于资料中的虚构摘要" if verdict is None else evidence["summary"]
                        content = json.dumps({"claims": [
                            {"text": "实验的所有基准都达到了 99.9%。",
                             "references": [{"number": evidence["number"], "quote": quote}]},
                        ]})
                    else:
                        self.assertFalse(body.get("tools"))
                        content = '{"claims":[]}' if "accepted_claims" in prompt else verdict
                    return text_reply(content)

                with (
                    local_model(handler) as endpoint,
                    patch.dict("os.environ", {"DEEPSEEK_API_KEY": "fixture-key", "DEEPSEEK_BASE_URL": endpoint,
                                              "DSH_MODEL": "deepseek-v4-flash"}),
                    self.client() as client,
                ):
                    result = client.post("/api/assistant", json={"question": "DeepSeek-R1 论文"}).json()
                    self.assertEqual(result["mode"], "本地检索")
                    self.assertNotIn("99.9%", result["answer"])
                    self.assertEqual(len(requests), 3 if condition == "unsupported_claim" else 2)


if __name__ == "__main__":
    unittest.main()
