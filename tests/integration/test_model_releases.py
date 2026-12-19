"""Vendor response -> collection -> exact library search, with no external requests."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import unquote

from fastapi.testclient import TestClient
import httpx

from app.api import create_app
from app.ingestion.catalog import FEED_ITEM_LIMIT, MODEL_SOURCES, parse_feed, parse_releases


BY_KEY = {source.key: source for source in MODEL_SOURCES}
LOG = """<article>
<h2 id="时间-2026-12-14">时间: 2026-12-14<a href="#x">\u200b</a></h2>
<h3>DeepSeek-V4.1-Flash-1214 更新</h3><p>测试新版 <code>deepseek-flash</code> 的工具调用。</p>
<h2>时间：2026-11-13</h2><h3>发布全家桶应用 API</h3><p>DeepSeek-V4 新增搜索选项。</p>
<h2>时间: 2026-09-10</h2><h3>开放搜索 API</h3><p>工具</p>
<h3>DeepSeek-V4.1-Flash 发布</h3><p>示例预览。</p>
<h2>时间: 2025-12-01</h2>
<h3>DeepSeek-V3.2</h3><p>基础版</p><h3>DeepSeek-V3.2-Speciale</h3><p>增强版</p>
<h2>时间：2025-01-20</h2><h3>deepseek-reasoner</h3><ul><li>新模型 DeepSeek-R1.</li></ul>
</article>"""


class ReleaseTests(unittest.TestCase):
    def test_dated_sections_include_older_aliases_without_api_notes(self):
        rows = parse_releases(LOG.encode(), BY_KEY["deepseek"])
        self.assertEqual(len({r["id"] for r in rows}), 4)
        self.assertEqual([r["published_at"][:10] for r in rows],
                         ["2026-12-14", "2026-09-10", "2025-12-01", "2025-01-20"])
        self.assertEqual(unquote(rows[0]["url"]), BY_KEY["deepseek"].url + "#时间-2026-12-14")
        self.assertIn("deepseek-flash", rows[0]["summary"])
        self.assertIn("Speciale", rows[2]["title"])
        self.assertIn("DeepSeek-R1", rows[3]["title"])
        self.assertNotIn("工具", rows[1]["summary"])
        self.assertTrue(all(r["category"] == "models" for r in rows))

    def test_claude_dates_and_model_launches_only(self):
        note = """### October 7, 2026
* We’ve launched **Claude Haiku 5.5** (\x60claude-haiku-5-5\x60).
### October 6, 2026
* We’ve launched [fast mode](https://example.org) for Claude Opus 4.6.
### May 22, 2025
* We've [launched Claude Opus 4 and Claude Sonnet 4](https://example.org).
"""
        a, b = parse_releases(note.encode(), BY_KEY["anthropic"])
        self.assertTrue(a["url"].endswith("/overview#october-7-2026"))
        self.assertIn("Sonnet 4", b["title"])
        self.assertIn("Opus 4", b["title"])
        self.assertNotIn("example.org", b["summary"])

    def test_registry_owner_path_visibility_and_time(self):
        content = b"""[
          {"id":"Else/Qwen","private":false,"createdAt":"2026-12-10T11:00:00Z"},
          {"id":"Qwen/../x","private":false,"createdAt":"2026-12-10T11:00:00Z"},
          {"id":"Qwen/Hidden","private":true,"createdAt":"2026-12-10T11:00:00Z"},
          {"id":"Qwen/BadDate","private":false,"createdAt":"yesterday"},
          {"id":"Qwen/Qwen4-35B","private":false,"createdAt":"2026-12-10T11:00:00Z"}
        ]"""
        row, = parse_releases(content, BY_KEY["hf-qwen"])
        self.assertEqual(row["url"], "https://huggingface.co/Qwen/Qwen4-35B")
        self.assertIn("创建时间", row["summary"])

    def test_mixed_feed_recovers_older_announcements_without_importing_entire_archive(self):
        titles = ["How to use GPT-6"] * FEED_ITEM_LIMIT + ["Gemini 4 is now available", "Other news"]
        items = "".join(f"<item><title>{t}</title><link>https://example.org/{i}</link></item>"
                        for i, t in enumerate(titles))
        rows = parse_feed(f"<rss>{items}</rss>".encode(), BY_KEY["deepmind"])
        self.assertEqual(len(rows), FEED_ITEM_LIMIT + 1)
        self.assertEqual([r["title"] for r in rows if r["category"] == "models"], [titles[-2]])

    def test_local_search_backfill_refresh_and_recovery(self):
        requests = []
        phase = "first"

        def handler(request):
            requests.append(request)
            if request.url.host == "api-docs.deepseek.com":
                if phase == "error":
                    return httpx.Response(200, text="<html>blocked</html>", headers={"etag": "bogus"})
                if request.headers.get("if-none-match") == "v1":
                    return httpx.Response(304)
                return httpx.Response(200, text=LOG if phase == "first" else LOG.replace("工具调用", "音频能力"),
                                      headers={"etag": "v1"})
            if request.url.path == "/api/models" and request.url.params["author"] == "Qwen":
                return httpx.Response(200, json=[{"id": "Qwen/Qwen4-35B", "private": False,
                                                  "createdAt": "2026-12-18T00:00:00Z"}])
            return httpx.Response(404)

        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", DEEPSEEK_API_KEY="", RADAR_HYBRID="0"):
            app = create_app(database=Path(folder) / "library.sqlite3", scheduler=False, transport=httpx.MockTransport(handler))
            with TestClient(app) as client:
                def search(q):
                    return client.get("/api/articles", params={"q": q, "category": "models"}).raise_for_status().json()

                def status():
                    return next(s for s in client.get("/api/state").json()["sources"] if s["key"] == "deepseek")

                self.assertFalse(search("DeepSeek"))
                self.assertEqual(status()["model_count"], 0)
                self.assertEqual(client.post("/api/refresh?scope=outside").status_code, 422)
                self.assertEqual(client.post("/api/refresh?scope=models", headers={"Origin": "https://bad.example"}).status_code, 403)
                self.assertFalse(requests)
                refresh = "/api/refresh?scope=models"
                first = client.post(refresh).raise_for_status().json()
                self.assertEqual((first["successful"], first["added"]), (2, 5))
                self.assertCountEqual([str(r.url) for r in requests], [s.url for s in MODEL_SOURCES])
                self.assertTrue(all("authorization" not in r.headers for r in requests))
                rows = search("deepseek")
                self.assertEqual(len(rows), 4)
                self.assertIn("1214", rows[0]["title"])
                self.assertEqual(rows, search("深度求索"))
                self.assertEqual(search("DeepSeek V4.1-Flash-1214"), [rows[0]])
                self.assertFalse(search("deepseek-v4.1-flash-1215"))
                self.assertFalse(search('") OR ("'))
                self.assertEqual(len(search("Qwen")), 1)
                self.assertEqual(status()["model_count"], 4)
                self.assertEqual(status()["latest_model_at"], rows[0]["published_at"])
                saved = rows[0]["id"]
                client.put("/api/bookmarks/" + saved, json={"saved": True}).raise_for_status()
                phase = "error"
                client.post(refresh).raise_for_status()
                err = status()
                self.assertEqual((err["state"], err["etag"], err["model_count"]), ("error", "v1", 4))
                self.assertEqual(search("1214")[0]["id"], saved)
                phase = "second"
                client.post("/api/refresh").raise_for_status()
                self.assertTrue(status()["not_modified"])
                self.assertEqual(status()["model_count"], 4)
                updated = client.post(refresh).raise_for_status().json()
                self.assertEqual((updated["added"], updated["updated"]), (0, 1))
                self.assertTrue(search("音频能力")[0]["saved"])
                self.assertFalse(search("工具调用"))
                repeated = client.post(refresh).raise_for_status().json()
                self.assertEqual((repeated["added"], repeated["updated"]), (0, 0))
