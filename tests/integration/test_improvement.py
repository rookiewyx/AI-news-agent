"""Release correctness and live request paths using temporary, offline workspaces."""
import asyncio
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from app.agent.harness_runtime import HarnessRuntime
from app.improvement import improvement
from app.improvement.improvement import Conflict, Improvement, Review, Revision
from app.ingestion.catalog import Source, make_article
from app.observability.telemetry import Tracing
from app.retrieval.reranker import Reranker
from app.retrieval.retrieval_policy import DEFAULT, describe
from app.storage.store import Store
from main import create_app


API = "/api/improvement"


class ImprovementAPI(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "workspace.db"

    @contextmanager
    def client(self, rerank="light"):
        transport = httpx.MockTransport(lambda _: self.fail("Unexpected network request"))
        app = create_app(database=self.path, transport=transport, scheduler=False, tracing=Tracing())
        with (patch.dict("os.environ", RADAR_HYBRID="0", RADAR_RERANK=rerank),
              patch.object(HarnessRuntime, "from_env", return_value=HarnessRuntime("disabled", "")),
              TestClient(app) as client):
            yield client

    def wait(self, client):
        deadline = monotonic() + 20
        while (view := client.get(API).raise_for_status().json())["running"]:
            self.assertLess(monotonic(), deadline)
            sleep(.05)
        return view

    def test_real_replay_requires_explicit_approval_persists_and_rolls_back_live_search(self):
        question = {"question": "NorthPier"}
        with self.client() as client:
            self.assertIn("javascript", client.get("/improvement.js").headers["content-type"])
            store = client.app.state.workspace.store
            record = make_article(Source("test", "Test", "", "engineering"), "North Pier activity",
                                  "private-article", "https://example.invalid/a", "2026-11-01")
            store.refresh_report([({"key": "fixture", "state": "ok"}, [record])], 0, "test")
            old = client.post("/api/assistant", json=question).json()
            self.assertEqual(old["evidence"], [])
            self.assertEqual(old["trace"][0]["policy_id"], DEFAULT)
            self.assertEqual(client.post(API + "/evaluate", json={"revision": 0}).status_code, 202)
            view = self.wait(client)
            self.assertFalse(view["error"])
            self.assertEqual(view["active"]["id"], DEFAULT)
            self.assertEqual(view["experience"]["priority"]["aliases"], 1)
            report = view["experiment"]
            self.assertEqual(report["status"], "pending")
            self.assertEqual(report["winner"]["id"], "aliases")
            self.assertNotIn("NorthPier", json.dumps(view))
            self.assertNotIn("private-article", json.dumps(view))
            self.assertEqual(client.post(API + "/evaluate", json={"revision": 0}).status_code, 409)
            cmd = {"experiment_id": report["id"], "revision": 0}
            self.assertEqual(client.post(API + "/approve", json=cmd | {"id": "coverage"}).status_code, 422)
            self.assertEqual(client.post(API + "/approve", json=cmd | {"experiment_id": 999}).status_code, 409)
            self.assertEqual(client.post(API + "/approve", json=cmd).json()["revision"], 1)
            self.assertEqual(client.post(API + "/approve", json=cmd).status_code, 409)
            self.assertEqual(len(store.find(demo=False)), 1)
            self.assertEqual(len([r for r in store.runs() if r["kind"] == "assistant"]), 1)
        with self.client() as client:
            live = client.post("/api/assistant", json=question).json()
            self.assertEqual(live["trace"][0]["policy_id"], "aliases")
            self.assertEqual(live["trace"][0]["extra_reads"], 1)
            self.assertEqual(live["evidence"][0]["title"], "North Pier activity")
            self.assertEqual(live["model_requests"], 0)
            self.assertEqual(client.post(API + "/rollback", json={"revision": 0}).status_code, 409)
            restored = client.post(API + "/rollback", json={"revision": 1}).json()
            self.assertEqual(restored["active"]["id"], DEFAULT)
            self.assertIsNone(restored["rollback"])
            self.assertEqual([x["action"] for x in restored["history"]], ["rollback", "approve"])
            reply = client.post("/api/assistant", json=question).json()
            self.assertFalse(reply["evidence"])
            self.assertEqual(reply["trace"][0]["policy_revision"], 2)

    def test_single_worker_failure_is_redacted_and_retryable(self):
        entered, release = Event(), Event()

        def fail(*args, **kwargs):
            entered.set()
            release.wait(5)
            raise RuntimeError("private-path")

        with self.client() as client, patch("app.improvement.improvement.optimize", side_effect=fail):
            for invalid in ({"revision": False}, {"revision": "0"}, {"revision": 0, "cache": "x"}):
                self.assertEqual(client.post(API + "/evaluate", json=invalid).status_code, 422)
            self.assertEqual(client.post(API + "/evaluate", json={"revision": 0},
                                         headers={"origin": "https://example.invalid"}).status_code, 403)
            self.assertEqual(client.post(API + "/evaluate", json={"revision": 0}).status_code, 202)
            self.assertTrue(entered.wait(3))
            self.assertEqual(client.post(API + "/evaluate", json={"revision": 0}).status_code, 409)
            self.assertEqual(client.post(API + "/rollback", json={"revision": 0}).status_code, 409)
            release.set()
            result = self.wait(client)
            self.assertNotIn("private-path", json.dumps(result))
            self.assertTrue(result["error"])
            self.assertIsNone(result["experiment"])
            self.assertEqual(result["revision"], 0)
            self.assertEqual(client.post(API + "/evaluate", json={"revision": 0}).status_code, 202)
            self.assertTrue(self.wait(client)["error"])


class ReleaseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "temp.db", reranker=Reranker(Path(folder.name)))
        self.control = Improvement(self.store)
        self.control.initialize()

    async def candidate(self, key, *, blocked=False):
        active, revision = self.control.current()
        score = {**describe(key), "blockers": ["未达标"] if blocked else []}
        self.control._save(revision, {"baseline": describe(active), "winner": None if blocked else score,
                                      "candidates": [score], "priority": {}})
        view = await self.control.view()
        return Review(revision=revision, experiment_id=view["experiment"]["id"])

    async def test_blocked_rejected_and_racing_approvals(self):
        blocked = await self.candidate("precision", blocked=True)
        with self.assertRaises(Conflict):
            await self.control.decide("approve", blocked)
        review = await self.candidate("precision")
        await self.control.decide("reject", review)
        self.assertEqual(self.control.current(), (DEFAULT, 1))
        with self.assertRaises(Conflict):
            await self.control.decide("approve", review)
        review = await self.candidate("coverage")
        results = await asyncio.gather(*(self.control.decide("approve", review) for _ in range(2)),
                                       return_exceptions=True)
        self.assertEqual(sum(isinstance(result, Conflict) for result in results), 1)
        self.assertEqual(self.control.current(), ("coverage", 2))

    async def test_multi_step_rollback_invalidates_pending_candidates(self):
        for key in ("coverage", "coverage+precision"):
            await self.control.decide("approve", await self.candidate(key))
        stale = await self.candidate("coverage+precision+aliases")
        state = await self.control.decide("rollback", Revision(revision=2))
        self.assertEqual(state["experiment"]["status"], "stale")
        self.assertEqual(state["active"]["id"], "coverage")
        with self.assertRaises(Conflict):
            await self.control.decide("approve", Review(revision=3, experiment_id=stale.experiment_id))
        await self.control.decide("rollback", Revision(revision=3))
        self.assertEqual(self.control.current(), (DEFAULT, 4))
        with self.assertRaises(Conflict):
            await self.control.decide("rollback", Revision(revision=4))

    async def test_only_exact_relocation_preserves_previous_approval_and_pending_review(self):
        # Simulate the pre-move BM25/light workspace without touching a user's database.
        old_signature = "8a0c54ceab83267da3bb27f928369016de3a1934dd3cabd3b028fabb56a035d7"
        self.control.signature = old_signature
        await self.control.decide("approve", await self.candidate("aliases"))
        pending = await self.candidate("coverage+aliases")
        before = await self.control.view()
        source = self.store.path.parent / "query_plan.py"
        source.write_bytes(b"# unchanged after move\r\n")
        expected = sha256(b"# unchanged after move\n").hexdigest()
        with patch.multiple(improvement, APP_DIR=source.parent, _POLICY_SOURCES=(source.name,),
                            _RELOCATED_SOURCE_SHA256=expected):
            moved = Improvement(self.store)
            moved.initialize()
            self.assertEqual(moved.signature, old_signature)
            self.assertEqual(moved.current(), ("aliases", 1))
            self.assertEqual(await moved.view(), before)

            source.write_bytes(b"# real change\n")
            changed = Improvement(self.store)
            changed.initialize()
            self.assertNotEqual(changed.signature, old_signature)
            self.assertEqual(changed.current(), (DEFAULT, 2))
            state = await changed.view()
            self.assertEqual(state["experiment"]["status"], "stale")
            self.assertEqual(state["history"][0]["action"], "reset")
            with self.assertRaises(Conflict):
                await changed.decide("approve", pending)

    async def test_backend_change_invalidates_pending_and_deployed_policies(self):
        await self.control.decide("approve", await self.candidate("aliases"))
        await self.candidate("coverage+aliases")
        (self.store.reranker.cache_dir / ".ready").touch()
        self.assertEqual(self.control.current()[0], DEFAULT)
        changed = await self.control.view()
        self.assertTrue(changed["restart_required"])
        self.assertEqual(changed["active"]["id"], DEFAULT)
        with self.assertRaises(Conflict):
            await self.control.evaluate(Revision(revision=1))
        fresh = Improvement(self.store)
        fresh.initialize()
        state = await fresh.view()
        self.assertEqual(state["active"]["id"], DEFAULT)
        self.assertEqual(state["history"][0]["action"], "reset")
        self.assertEqual(state["experiment"]["status"], "stale")

    async def test_release_history_and_review_status_commit_atomically(self):
        review = await self.candidate("coverage")
        with patch.object(self.control, "_record", side_effect=sqlite3.OperationalError("injected")):
            with self.assertRaises(sqlite3.OperationalError):
                await self.control.decide("approve", review)
        self.assertEqual(self.control.current(), (DEFAULT, 0))
        self.assertEqual((await self.control.view())["experiment"]["status"], "pending")

    async def test_shutdown_stops_before_next_case_without_writing_a_partial_score(self):
        def block(*args, stop, **kwargs):
            stop.wait(3)
            raise InterruptedError

        with patch("app.improvement.improvement.optimize", side_effect=block):
            await self.control.evaluate(Revision(revision=0))
            await asyncio.wait_for(self.control.close(), 5)
        self.assertIsNone((await self.control.view())["experiment"])
        self.assertEqual(self.control.current(), (DEFAULT, 0))
