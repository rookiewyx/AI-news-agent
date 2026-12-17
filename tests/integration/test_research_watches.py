"""Run local research watches through HTTP, including restarts, concurrent checks and rollback."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx

from app.api import create_app
from app.ingestion.catalog import ARXIV_SOURCE, make_article
from app.workflow import paper_comparison


def article(number, revision=1, topic="Orion", summary="We propose a memory encoder."):
    return make_article(ARXIV_SOURCE, f"{topic} study {number}", summary,
                        f"https://arxiv.org/abs/2603.{number:05d}v{revision}", "2026-03-01")


class ResearchWatchTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "test.db"
        self.enterContext(patch.dict("os.environ", {"DEEPSEEK_API_KEY": "", "RADAR_OTLP_ENDPOINT": "",
                                                   "RADAR_HYBRID": "0", "RADAR_RERANK": "off"}))
        self.requests = []
        self.connect()
        self.addCleanup(lambda: self.client.__exit__(None, None, None))
        self.save(article(1), article(2))

    def connect(self):
        app = create_app(database=self.path, scheduler=False, transport=httpx.MockTransport(self.fetch))
        self.client = TestClient(app).__enter__()
        self.store = app.state.workspace.store

    def restart(self):
        self.client.__exit__(None, None, None)
        self.connect()

    def fetch(self, request):
        self.requests.append(request.url.host)
        return httpx.Response(200, text="""<feed><entry><id>http://arxiv.org/abs/2603.00440v1</id>
            <title>Sirius retrieval</title><summary>We propose a sparse index.</summary>
            <published>2026-03-03T12:00:00Z</published><updated>2026-03-03T12:00:00Z</updated>
            <category term="cs.AI"/></entry></feed>""")

    def save(self, *papers):
        with self.store.connection() as db:
            self.store._save_articles(db, papers)

    def post(self, path, **body):
        return self.client.post(path, json=body).raise_for_status().json()

    def deep(self, topic="Orion"):
        report = self.post("/api/reports", request_id=uuid4().hex, topic=topic, deep=True)
        return self.post("/api/reports/" + report["id"] + "/run")

    def follow(self, job):
        watch = self.post("/api/watches", report_id=job["id"])
        self.route = "/api/watches/" + watch["id"]
        return watch

    def wait_for(self, count):
        for _ in range(200):
            watch, = self.client.get("/api/watches").raise_for_status().json()["items"]
            if len(watch["versions"]) == count and not watch["updating"]:
                return watch
            time.sleep(.04)
        self.fail(f"Expected {count} versions, got {len(watch['versions'])} with {watch['message']}")

    def test_opt_in_and_equivalent_topics(self):
        self.assertEqual(self.client.get("/watches.js").headers["content-type"].split(";")[0], "text/javascript")
        for deep in (False, True):
            job = self.post("/api/reports", request_id=uuid4().hex, topic="Orion", deep=deep)
            self.assertEqual(self.client.post("/api/watches", json={"report_id": job["id"]}).status_code, 409)
        first = self.deep()
        self.assertEqual(self.client.post("/api/watches", json=dict(report_id=first["id"], planner="model")).status_code, 422)
        watch = self.follow(first)
        repeat = self.follow(self.deep("ORION"))
        self.assertEqual(repeat["id"], watch["id"])
        self.assertEqual([v["report_id"] for v in repeat["versions"]], [first["id"]])
        self.assertFalse(self.requests)

    def test_noop_then_concurrent_revision_only_collects_changed_paper(self):
        first = self.deep()
        self.follow(first)
        self.store.bookmark(article(1)["id"], True)
        self.save(article(1), article(9, topic="Vega"))
        check = self.route + "/check"
        with patch.object(paper_comparison, "collect", wraps=paper_comparison.collect) as collect:
            self.assertEqual(len(self.post(check)["versions"]), 1)
            collect.assert_not_called()
            self.save(article(1, 2, summary="We propose a new encoder. Accuracy on MMLU is 83%."))
            with ThreadPoolExecutor(max_workers=3) as pool:
                checks = list(pool.map(self.post, [check] * 3))
            self.assertEqual([len(w["versions"]) for w in checks], [2] * 3)
            collect.assert_called_once()
            self.assertEqual(collect.call_args.args[1], [article(1)["id"]])
        newest, oldest = checks[0]["versions"]
        self.assertEqual(oldest["report_id"], first["id"])
        change, = newest["diff"]["changed"]
        self.assertEqual((change["before_revision"], change["after_revision"]), (1, 2))
        self.assertIn("摘要", change["fields"])
        report = self.client.get("/api/reports/" + newest["report_id"]).json()
        self.assertEqual(report["rounds"][0]["checked"], 1)
        self.assertEqual(report["execution"]["model_calls"], 0)
        self.assertIn("复用 1 篇", report["plan_note"])
        self.assertFalse(self.requests)

    def test_insufficient_topic_gets_first_report_after_explicit_search(self):
        self.save(article(3, topic="Sirius"))
        job = self.deep("Sirius")
        self.assertEqual(job["status"], "interrupted")
        self.assertEqual(self.follow(job)["versions"], [])
        self.assertFalse(self.requests)
        response = self.post("/api/papers/search", query="Sirius", providers=["arxiv"])
        self.assertEqual(response["added"], 1)
        version, = self.wait_for(1)["versions"]
        self.assertIsNone(version["diff"])
        self.assertNotEqual(version["report_id"], job["id"])
        self.assertEqual(self.client.get("/api/reports/" + job["id"]).json()["status"], "interrupted")
        self.assertEqual(self.requests, ["export.arxiv.org"])

    def test_follow_from_outdated_snapshot_includes_preexisting_changes(self):
        job = self.deep()
        self.save(article(1, 2), article(3))
        self.follow(job)
        latest, original = self.wait_for(2)["versions"]
        self.assertEqual(original["report_id"], job["id"])
        self.assertEqual(latest["diff"]["added"][0]["id"], article(3)["id"])
        self.assertEqual(latest["diff"]["changed"][0]["after_revision"], 2)
        self.assertFalse(self.requests)

    def test_pause_catchup_restart_and_unfollow_preserve_reports(self):
        first = self.deep()
        url = "/api/reports/" + first["id"]
        self.post(url + "/approve")
        original = self.client.get(url + "/export").raise_for_status().content
        self.follow(first)
        self.assertFalse(self.post(self.route + "/pause")["enabled"])
        self.save(article(3))
        self.restart()
        self.assertFalse(self.wait_for(1)["enabled"])
        self.assertEqual(self.client.post(self.route + "/check").status_code, 409)
        self.assertEqual(len(self.post(self.route + "/resume")["versions"]), 2)
        self.save(article(1, 2))
        self.restart()
        versions = self.wait_for(3)["versions"]
        self.assertTrue(self.client.delete(self.route).raise_for_status().json()["deleted"])
        self.assertEqual(self.client.get("/api/watches").json()["items"], [])
        for version in versions:
            self.client.get("/api/reports/" + version["report_id"]).raise_for_status()
        self.assertEqual(self.client.get(url + "/export").content, original)
        self.assertFalse(self.requests)

    def test_rollback_retries_same_inputs_without_orphaned_report(self):
        self.follow(self.deep())
        self.save(article(3))
        with patch.object(self.store, "_log", side_effect=OSError("private text")):
            with self.assertLogs("app.workflow.research_watches", "WARNING") as logs:
                failed = self.client.post(self.route + "/check")
            self.assertEqual(failed.status_code, 503)
            self.assertNotIn("private text", failed.text + str(logs.output))
        self.assertEqual(len(self.client.get("/api/reports").json()), 1)
        self.assertEqual(len(self.post(self.route + "/check")["versions"]), 2)
        self.assertEqual(len(self.client.get("/api/reports").json()), 2)

    def test_non_evidence_does_not_pull_in_old_unselected_papers(self):
        self.save(article(3))
        self.follow(self.deep())
        self.save(article(4, summary="Unrelated background."))
        watch = self.post(self.route + "/check")
        self.assertEqual(watch["matched"], 4)
        self.assertEqual(len(watch["versions"]), 1)

    def test_revised_paper_losing_evidence_can_be_replaced_from_local_candidates(self):
        self.save(article(3))
        first = self.deep()
        self.follow(first)
        old = first["paper_ids"][0]
        number = next(i for i in range(1, 4) if article(i)["id"] == old)
        self.save(article(number, 2, summary="A general overview."))
        change = self.post(self.route + "/check")["versions"][0]["diff"]
        self.assertEqual([item["id"] for item in change["removed"]], [old])
        self.assertEqual(len(change["added"]), 1)
        self.assertNotIn(change["added"][0]["id"], first["paper_ids"])
