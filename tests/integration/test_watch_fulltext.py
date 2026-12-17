"""A local topic watch can suggest downloads, but only a confirmed batch can fetch them."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from app.agent.harness_runtime import HarnessRuntime
from app.api import create_app
from app.ingestion.catalog import ARXIV_SOURCE, make_article
from app.storage.store import Store


def article(n, revision=1):
    topic = "Orion" if n < 3 else "Lumen"
    return make_article(ARXIV_SOURCE, f"{topic} study {n}", "We propose a sparse memory encoder.",
                        f"https://arxiv.org/abs/2610.1000{n}v{revision}", f"2026-10-0{n}")


class WatchFulltextTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict("os.environ", {"RADAR_HYBRID": "0", "RADAR_RERANK": "off",
                                                    "DEEPSEEK_API_KEY": "fixture", "RADAR_OTLP_ENDPOINT": ""}))
        self.model = self.enterContext(patch.object(HarnessRuntime, "run", side_effect=AssertionError("model call")))
        self.store = Store(Path(folder) / "watch.db")
        self.articles = [article(1), article(2, 2), article(3)]
        with self.store.connection() as db:
            self.store._save_articles(db, self.articles)
        self.requests = []
        gate = asyncio.Lock()
        self.enterContext(patch("app.api.ArxivGate", return_value=gate))

        async def respond(request):
            self.requests.append((request.method, str(request.url), gate.locked()))
            return httpx.Response(200, text="""<article>
                <h2>Methods</h2><p>We introduce a gated memory encoder.</p>
                <h2>Results</h2><p>On MMLU, accuracy is 81%.</p>
                <h2>Limitations</h2><p>Our method cannot handle unseen data.</p>
                </article>""")

        app = create_app(database=self.store.path, scheduler=False, transport=httpx.MockTransport(respond))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://testserver"))
        created = await self.client.post("/api/reports", json=dict(topic="Orion", request_id="seed", deep=True))
        report = created.raise_for_status().json()["id"]
        self.base = "/api/reports/" + report
        first = (await self.client.post(self.base + "/run")).raise_for_status().json()
        self.assertEqual(first["status"], "review")
        self.assertIn("全文", first["comparison"]["audit"]["gaps"])
        (await self.client.post(self.base + "/approve")).raise_for_status()
        self.original = (await self.client.get(self.base + "/export")).raise_for_status().content
        watch = (await self.client.post("/api/watches", json={"report_id": report})).raise_for_status().json()
        self.watch = "/api/watches/" + watch["id"]
        self.route = self.watch + "/fulltext"
        self.assertTrue(watch["enabled"])
        self.assertEqual([v["report_id"] for v in watch["versions"]], [report])
        self.papers = [dict(id=r["id"], revision=r["revision"]) for r in watch["recommendations"]]
        self.assertCountEqual(self.papers, [dict(id=a["id"], revision=a["revision"]) for a in self.articles[:2]])
        self.assertTrue(all(r["reason"] for r in watch["recommendations"]))
        self.body = dict(request_id="download", papers=self.papers)
        self.assertFalse(self.requests)

    async def asyncTearDown(self):
        self.model.assert_not_awaited()

    async def batches(self):
        return (await self.client.get("/api/papers/batches")).raise_for_status().json()["items"]

    async def test_confirm_once_updates_both_papers_in_one_new_reviewable_version(self):
        response, duplicate = await asyncio.gather(*(self.client.post(self.route, json=self.body) for _ in range(2)))
        self.assertEqual(response.status_code, 202, response.text)
        batch_id = response.json()["id"]
        self.assertEqual(duplicate.status_code, 202, duplicate.text)
        self.assertEqual(duplicate.json()["id"], batch_id)
        async with asyncio.timeout(20):
            while (batch := (await self.batches())[0])["status"] != "completed":
                await asyncio.sleep(0.05)
            # A UI visit or a manual scan must not be necessary to generate a new report.
            while True:
                reports = (await self.client.get("/api/reports")).raise_for_status().json()
                if len(reports) > 1 and reports[0]["status"] == "review":
                    break
                await asyncio.sleep(0.05)
            while True:
                watch, = (await self.client.get("/api/watches")).raise_for_status().json()["items"]
                if not watch["updating"] and len(watch["versions"]) > 1:
                    break
                await asyncio.sleep(0.05)

        self.assertEqual(batch["id"], batch_id)
        self.assertEqual([item["status"] for item in batch["items"]], ["done", "done"])
        replay = await self.client.post(self.route, json=self.body)
        self.assertEqual(replay.raise_for_status().json()["id"], batch_id)
        for different in (self.papers[:1], [self.papers[0] | {"revision": 9}, self.papers[1]]):
            conflict = await self.client.post(self.route, json=self.body | {"papers": different})
            self.assertEqual(conflict.status_code, 409)
        self.assertEqual(len(await self.batches()), 1)
        self.assertCountEqual(self.requests, [("GET", "https://arxiv.org/html/2610.10001v1", True),
                                              ("GET", "https://arxiv.org/html/2610.10002v2", True)])
        self.assertEqual(watch["recommendations"], [])
        self.assertEqual([v["number"] for v in watch["versions"]], [2, 1])
        latest, original = watch["versions"]
        self.assertEqual(self.base, "/api/reports/" + original["report_id"])
        self.assertEqual(latest["report_id"], reports[0]["id"])
        self.assertEqual(latest["level_label"], "支撑较强")
        self.assertCountEqual(latest["diff"]["resolved"], ["全文", "定量结果", "局限"])
        self.assertEqual(len(latest["diff"]["changed"]), 2)
        self.assertTrue(all("全文" in item["fields"] for item in latest["diff"]["changed"]))
        path = "/api/reports/" + latest["report_id"]
        self.assertEqual((await self.client.get(path + "/export")).status_code, 409)
        (await self.client.post(path + "/approve")).raise_for_status()
        markdown = (await self.client.get(path + "/export")).raise_for_status().text
        self.assertIn("## 本版证据变化", markdown)
        self.assertIn("On MMLU, accuracy is 81%.", markdown)
        self.assertEqual((await self.client.get(self.base + "/export")).content, self.original)

    async def test_invalid_or_out_of_scope_selection_cannot_start_downloads(self):
        one = self.papers[0]
        for invalid in (dict(papers=[]), dict(papers=[one, one]), dict(papers=[one | {"url": "https://bad.invalid"}]),
                        dict(papers=[one | {"id": "not-an-id"}]), dict(planner="model"),
                        dict(papers=[dict(id=f"{n:024x}", revision=1) for n in range(6)])):
            with self.subTest(invalid=invalid):
                response = await self.client.post(self.route, json=self.body | invalid)
                self.assertEqual(response.status_code, 422, response.text)
        unrelated = dict(id=self.articles[2]["id"], revision=1)
        for bad in (unrelated, one | {"revision": one["revision"] + 1}):
            response = await self.client.post(self.route, json=self.body | {"papers": [bad]})
            self.assertEqual(response.status_code, 409, response.text)
        (await self.client.post(self.watch + "/pause")).raise_for_status()
        self.assertEqual((await self.client.post(self.route, json=self.body)).status_code, 409)
        self.assertFalse(await self.batches())
        self.assertFalse(self.requests)

    async def test_revision_advanced_between_recommendation_and_confirmation(self):
        with self.store.connection() as db:
            self.store._save_articles(db, [article(1, 3)])
        response = await self.client.post(self.route, json=self.body)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertFalse(await self.batches())
        self.assertFalse(self.requests)

    async def test_same_revision_cannot_redirect_an_earlier_approval(self):
        with self.store.connection() as db:
            db.execute("UPDATE articles SET url=? WHERE id=?",
                       ("https://arxiv.org/abs/2610.99999", self.papers[0]["id"]))
        response = await self.client.post(self.route, json=self.body)
        self.assertEqual(response.status_code, 409)
        self.assertFalse(await self.batches())
        self.assertFalse(self.requests)
