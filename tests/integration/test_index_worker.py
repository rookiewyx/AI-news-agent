"""Exercise background indexing without downloads, sqlite-vec or an API key."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from app.ingestion.catalog import Source, make_article
from app.retrieval.index_worker import IndexWorker
from app.retrieval.vector_index import BACKFILL_BATCH, VectorIndex, fingerprint
from app.storage.store import Store
from main import create_app


class FakeExtension:
    @staticmethod
    def load(db):
        db.create_function("vec_distance_cosine", 2, lambda a, b: abs(float(a) - float(b)))
        return FakeExtension

    @staticmethod
    def serialize_float32(value):
        return str(value).encode()


def article(i, summary="ordinary", published="2026-11-30"):
    return make_article(Source("test", "Test", "", "papers"), f"Record {i}", summary,
                        f"https://example.invalid/{i}", published)


class IndexTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        extension = patch("app.retrieval.vector_index.load_extension", side_effect=FakeExtension.load)
        extension.start()
        self.addCleanup(extension.stop)
        self.index = VectorIndex(Path(folder.name))
        self.encoded = []

        def encode(texts):
            self.encoded.extend(texts)
            return [0 if "similar" in text else 0.6 for text in texts]

        self.index.encode = encode
        self.store = Store(Path(folder.name) / "test.db", vector_index=self.index)

    def save(self, *items):
        self.store.refresh_report([({"key": "test", "state": "ok"}, items)], 0, "manual")

    def test_query_is_read_only_and_uses_the_full_semantic_question(self):
        self.save(article(1))
        diagnostics = {}
        request = dict(demo=False, query="record", dense_query="similar wording", diagnostics=diagnostics)
        self.assertEqual(len(self.store.find(**request)), 1)
        self.assertEqual(diagnostics["fallback"], "index_warming")
        self.assertFalse(self.encoded)
        self.store.prepare_index()
        self.encoded.clear()
        rows = self.store.find(**request, dense_only_max_distance=0.5)
        self.assertEqual(self.encoded, ["similar wording"])
        self.assertEqual(diagnostics["dense_hits"], 1)
        self.assertEqual(diagnostics["lexical_hits"], 1)
        self.assertFalse(diagnostics["dense_rejected"])
        self.assertNotIn("distance", rows[0])
        request["query"] = "unknown"
        self.assertEqual(self.store.find(**request, dense_only_max_distance=0.5), [])
        self.assertTrue(diagnostics["dense_rejected"])
        self.assertAlmostEqual(diagnostics["best_dense_distance"], 0.6)
        self.assertEqual(len(self.store.find(**request)), 1)
        self.assertFalse(diagnostics["dense_rejected"])

    def test_read_only_tool_shares_only_a_complete_index_and_preserves_semantic_hits(self):
        from app.tools.research_tools import ResearchTools, RetrievalScope
        from app.agent.assistant import Assistant
        self.save(article(1, "unrelated words"))
        reader = Store(self.store.path, read_only=True, vector_index=self.index)
        with self.assertRaises(RuntimeError):
            reader.prepare_index()
        query = {"query": "跨语言查询", "days": 0}
        signals = {}
        self.assertFalse(reader.find(demo=False, diagnostics=signals, **query))
        self.assertEqual(signals["fallback"], "index_warming")
        self.assertFalse(self.encoded)
        self.store.prepare_index()
        self.encoded.clear()
        tools = ResearchTools(reader, False)
        result = tools.execute("search_news", query)
        self.assertEqual(self.encoded, [query["query"]])
        self.assertEqual(result.code, "ok")
        self.assertTrue(tools.batches[0]["semantic"])
        self.assertNotIn(query["query"], str(tools.trace))
        state = dict(target="原问题", scope=RetrievalScope(demo=False), policy_id="standard", evidence=[])
        self.assertEqual(Assistant._checked_batches(state, [], tools.evidence, tools.batches), tools.evidence)
        self.assertFalse(Assistant._checked_batches(state, [], tools.evidence,
                                                    [dict(tools.batches[0], semantic=False)]))

    def test_child_search_returns_exact_parent_and_invalidates_on_reparse(self):
        from app.ingestion import paper_text
        from app.ingestion.catalog import ARXIV_SOURCE

        article = make_article(ARXIV_SOURCE, "Original title", "Abstract only",
                               "https://arxiv.org/abs/2611.11111v1", "2026-11-30")
        self.save(article)
        key = article["id"]
        original, _, _ = paper_text._prepare(self.store, key)

        def cache(text):
            paper_text._save(self.store, key, original, "html", original["url"], text.encode(),
                             [("Experiments", "Sec. 4", text, "S4")])

        parent = "Repeatable evaluation. " * 28 + "similar evidence"
        cache(parent)
        diagnostics = {}
        args = dict(demo=False, query="similar", dense_only_max_distance=.1, diagnostics=diagnostics)
        self.store.prepare_index()
        self.assertTrue(any("Experiments" in s and "Original title" in s for s in self.encoded))
        # Zero lexical overlap. Only the second child has the matching vector.
        args["query"] = "unseenword"
        self.index.encode = lambda texts: [0 for _ in texts]
        hits = self.store.find(**args)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["passage"]["text"], parent)
        self.assertEqual(hits[0]["passage"]["ordinal"], 1)
        self.assertEqual(diagnostics["passage_dense_hits"], 1)
        self.assertEqual(self.store.find(**args, saved=True), [])
        self.assertEqual(self.store.find(**args, hybrid=False), [])
        cache("New experiments")
        self.assertEqual(self.store.find(**args), [])
        self.assertEqual(diagnostics["passage_fallback"], "index_warming")
        with self.store.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM paper_passage_vectors").fetchone()[0], 0)

    def test_interruption_restart_and_old_article_recall(self):
        oldest = article(0, "similar document", "2019-01-01")
        self.save(oldest, *(article(i) for i in range(1, 515)))
        stop = Event()

        def interrupt(progress):
            if progress["indexed"] >= BACKFILL_BATCH:
                stop.set()

        partial = self.store.prepare_index(on_progress=interrupt, stop=stop)
        self.assertEqual(partial["indexed"], BACKFILL_BATCH)
        request = dict(demo=False, query="similarity", dense_query="similar wording", limit=1)
        self.assertFalse(self.store.find(**request))  # No partially ranked results.
        restored = Store(self.store.path, vector_index=self.index)
        ready = restored.prepare_index()
        self.assertEqual(ready["indexed"], ready["total"])
        self.assertEqual(restored.find(**request)[0]["id"], oldest["id"])
        self.assertEqual(self.encoded.count("Record 0\nsimilar document"), 1)

    def test_refresh_during_encoding_discards_stale_embedding(self):
        old, new = article(0), article(0, "similar document")
        self.save(old)
        encode = self.index.encode

        def revise(texts):
            self.index.encode = encode
            self.save(new)
            return encode(texts)

        self.index.encode = revise
        self.store.prepare_index()
        with self.store.connection() as db:
            cached = db.execute("SELECT fingerprint FROM article_vectors WHERE article_id=?", (old["id"],)).fetchone()
        self.assertEqual(cached[0], fingerprint(new["title"], new["summary"]))
        self.save(article(0, "replaced"))
        stats = {}
        self.store.find(demo=False, query="replaced", diagnostics=stats)
        self.assertEqual(stats["fallback"], "index_warming")
        self.store.find(demo=True, query="DeepSeek", diagnostics=stats)
        self.assertFalse(stats["fallback"])  # Demo scope was untouched.

    def test_legacy_cache_validation_and_missing_runtime(self):
        self.save(article(0), article(1))
        self.store.prepare_index()
        with self.store.connection() as db:
            db.execute("DELETE FROM kv WHERE key='vector_encoding'")
            db.execute("UPDATE article_vectors SET fingerprint='old' WHERE article_id=?", (article(0)["id"],))
        restored = Store(self.store.path, vector_index=self.index)
        self.encoded.clear()
        restored.prepare_index()
        self.assertIn("Record 0\nordinary", self.encoded)
        self.assertNotIn("Record 1\nordinary", self.encoded)
        with patch("app.retrieval.vector_index.load_extension", side_effect=ImportError):
            stats = {}
            rows = restored.find(demo=False, query="record", diagnostics=stats)
            self.assertEqual(len(rows), 2)
            self.assertEqual(stats["fallback"], "dense_unavailable")

    def test_worker_retries_on_next_refresh_and_drains_before_shutdown(self):
        async def wait_for(state):
            async with asyncio.timeout(5):
                while worker.status()["state"] != state:
                    await asyncio.sleep(0.01)

        async def exercise():
            disabled = IndexWorker(Store(self.store.path, read_only=True))
            disabled.start()
            disabled.request()
            await disabled.close()
            self.assertEqual(disabled.status()["state"], "disabled")
            try:
                with self.assertLogs("app.retrieval.index_worker", level="WARNING"), patch(
                    "app.retrieval.vector_index.load_extension", side_effect=ImportError
                ):
                    worker.start()
                    await wait_for("error")
                worker.request()
                worker.request()
                await wait_for("ready")
                before = worker.status()["indexed"]
                self.save(article(20))
                worker.request()
                await wait_for("ready")
                self.assertEqual(worker.status()["indexed"], before + 1)
                self.assertEqual(worker.status()["total"], before + 1)
            finally:
                await worker.close()
            self.assertEqual(worker.status()["state"], "stopped")

        worker = IndexWorker(self.store)
        asyncio.run(exercise())

    def test_web_refresh_starts_background_index_without_scheduling(self):
        started, release = Event(), Event()
        encode = self.index.encode

        def hold_background(texts):
            started.set()
            if not release.wait(5):
                raise TimeoutError("background encoder stalled")
            return encode(texts)

        def feed(request):
            if request.url.host != "openai.com":
                return httpx.Response(404)
            return httpx.Response(200, text="""<rss><channel><item><title>New similar model</title>
                <link>https://example.invalid/model</link></item></channel></rss>""")

        def wait_ready():
            deadline = monotonic() + 5
            while monotonic() < deadline:
                status = client.get("/api/health").json()["index"]
                if status["state"] == "ready":
                    return status["indexed"]
                sleep(0.01)
            self.fail("Index did not become ready")

        self.index.encode = hold_background
        app = create_app(database=self.store.path, transport=httpx.MockTransport(feed), scheduler=False)
        env = {"RADAR_HYBRID": "1", "DEEPSEEK_API_KEY": "", "RADAR_OTLP_ENDPOINT": ""}
        with patch.dict("os.environ", env), patch("app.api.VectorIndex", return_value=self.index), TestClient(app) as client:
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(client.get("/api/health").json()["index"]["state"], "building")
                self.assertTrue(client.get("/api/articles?q=DeepSeek").json())
            finally:
                release.set()
            before = wait_ready()
            self.assertEqual(client.post("/api/refresh").json()["added"], 1)
            self.assertEqual(wait_ready(), before + 1)
            self.assertEqual(client.get("/api/articles?q=similarity").json()[0]["title"], "New similar model")
        self.assertEqual(app.state.workspace.index.status()["state"], "stopped")
