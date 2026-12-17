"""Scope enforcement with the real ledger, read-only SQLite and in-process MCP."""
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from app.agent.harness_runtime import HarnessRuntime, normalize_usage, read_usage, token_count
from app.ingestion.catalog import Source, make_article
from app.storage.store import Store
from app.tools.radar_mcp import make_server
from app.tools.research_tools import ResearchTools, RetrievalScope, cite


class ToolScopeTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "scope.sqlite3")
        self.readonly = Store(self.store.path, read_only=True)

    def insert(self, title, stamp, *, category="models", saved=False):
        article = make_article(Source("fixture", "Fixture", "", category), title, "Test article.",
                               f"https://example.invalid/{title}", stamp)
        self.store.refresh_report([({"key": "fixture", "state": "ok"}, [article])], 0, "fixture")
        if saved:
            self.store.bookmark(article["id"], True)

    def test_harness_to_mcp_preserves_calendar_window_and_category(self):
        self.insert("previous", "2025-01-01T23:59:59+08:00")
        self.insert("midnight", "2025-01-02T00:00:00+08:00")
        self.insert("tomorrow", "2025-01-03T00:00:00+08:00")
        self.insert("other", "2025-01-02T08:00:00+08:00", category="papers")
        self.insert("undated", "")
        scope = RetrievalScope(after="2025-01-01T16:00:00+00:00", before="2025-01-02T16:00:00+00:00",
                               category="models")

        async def tool_calls(path):
            server = make_server(path)
            await server.call_tool("search_news", {})
            await server.call_tool("search_news", {"category": "papers", "days": 0})
            await server.call_tool("search_news", {"days": 0})

        # Replace the model transport only. Let HarnessRuntime write and re-read the real ledger.
        with patch("deepseek_harness.DeepSeekHarness") as sdk:
            def collect(*_):
                asyncio.run(tool_calls(Path(sdk.call_args.kwargs["cwd"]) / "evidence.json"))
                events = [
                    {"type": "assistant/message", "data": {"content": [{"type": "text", "text": "ok"}]}},
                    {"type": "turn/end", "data": {"reason": {"kind": "completed"}}},
                ]
                return events, 1, normalize_usage(7)

            with patch.object(HarnessRuntime, "_collect", side_effect=collect):
                runtime = HarnessRuntime(model="fixture", api_key="fake")
                result = asyncio.run(runtime.run("", "", database=self.store.path, scope=scope))
        self.assertEqual([(row["number"], row["title"]) for row in result.evidence], [(1, "midnight")])
        self.assertEqual([event["hits"] for event in result.trace], [1, 0, 1])
        self.assertEqual(result.trace[1]["status"], "scope_conflict")
        self.assertEqual(result.tokens, 7)
        self.assertEqual(result.answer, "ok")
        self.assertEqual(result.usage["unknown"], 7)

    def test_bookmarks_and_demo_are_independent_boundaries(self):
        self.insert("saved", "2025-02-01", saved=True)
        self.insert("unsaved", "2025-02-02")
        sample = self.store.find(demo=True, limit=1)[0]
        self.store.bookmark(sample["id"], True)
        scope = RetrievalScope(saved=True, demo=None)
        tools = ResearchTools(self.readonly, False, scope=scope, allow_saved=True)
        self.assertEqual(tools.execute("search_news", {}).code, "permission_denied")
        rows = tools.call("list_saved", {})["evidence"]
        self.assertCountEqual([row["title"] for row in rows], ["saved", sample["title"]])
        self.assertTrue(all(scope.allows(row) and row["saved"] for row in rows))
        live = ResearchTools(self.readonly, False, scope=RetrievalScope(demo=False, saved=True), allow_saved=True)
        self.assertEqual([row["title"] for row in live.call("list_saved", {})["evidence"]], ["saved"])
        public = ResearchTools(self.readonly, False)
        self.assertEqual(public.execute("list_saved", {}).code, "permission_denied")

    def test_rolling_window_can_only_shrink(self):
        now = datetime.now(timezone.utc)
        for hours in (1, 30, 72):
            self.insert(f"age-{hours}", (now - timedelta(hours=hours)).isoformat())
        scope = RetrievalScope(after=(now - timedelta(hours=48)).isoformat(timespec="seconds"))
        tools = ResearchTools(self.readonly, False, scope=scope)
        for days, count in ((0, 2), (365, 2), (1, 1)):
            self.assertEqual(len(tools.call("search_news", {"days": days})["evidence"]), count)
        self.assertEqual(len(tools.evidence), 2)
        self.assertIn("error", tools.call("search_news", {"after": ""}))

    def test_citation_metadata_allows_independent_fallback_check(self):
        self.insert("before", "2026-01-01")
        self.insert("inside", "2026-01-02", saved=True)
        self.insert("after", "2026-01-03")
        rows = cite(self.store.find(demo=False))
        scope = RetrievalScope(after="2026-01-02T00:00:00+00:00", before="2026-01-03T00:00:00+00:00",
                               saved=True, category="models")
        self.assertEqual([row["number"] for row in rows if scope.allows(row)], [2])
        for other in ({"saved": False}, {"saved": "false"}, {"saved": 1}, {"demo": True}, {"category": "papers"},
                      {"published_at": None}, {"published_at": scope.before}):
            self.assertFalse(scope.allows(rows[1] | other))


class HarnessUsageTests(unittest.TestCase):
    def test_counter_formats_and_unattributed_totals(self):
        expected = dict(input=12, output=7, cache_read=3, cache_write=2, unknown=0)
        for usage in (dict(input_tokens=12, output_tokens=7, cache_read_input_tokens=3,
                           cache_creation_input_tokens=2),
                      dict(input=12, output=7, cacheRead=3, cacheWrite=2, totalTokens=24)):
            self.assertEqual(token_count(usage), 24)
            self.assertEqual(read_usage(usage), expected)
        self.assertEqual(read_usage({"total_tokens": 26, "input_tokens": 12})["unknown"], 14)
        self.assertEqual(read_usage({"totalTokens": 8, "input": 10}), normalize_usage(8))
        self.assertEqual(read_usage({"input": True, "output": -1}), normalize_usage(0))

    def test_harness_uses_one_snapshot_per_step(self):
        def event(kind, **data):
            return SimpleNamespace(method="session.event", payload={
                "sessionId": "test", "event": {"type": kind, "data": data}})

        sdk = MagicMock()
        sdk.start_session.return_value.id = "test"
        subscription = sdk.client.subscribe_session_notifications.return_value.__enter__.return_value
        subscription.next.side_effect = [
            event("step/start"), event("request/usage", usage={"total_tokens": 66}),
            event("assistant/message", message={"usage": {"input_tokens": 50, "output_tokens": 16}}),
            event("step/end", usage={"totalTokens": 66}),
            event("step/start"), event("llm/usage", usage={"input": 42, "output": 3, "cacheRead": 8}),
            event("step/end", usage={"output": 3}),
            SimpleNamespace(method="session.status", payload={"sessionId": "test", "status": "idle"}),
        ]
        _, requests, usage = HarnessRuntime._collect(sdk, "test", None, 3, Event())
        self.assertEqual(requests, 2)
        self.assertEqual(usage, dict(input=92, output=19, cache_read=8, cache_write=0, unknown=0))
