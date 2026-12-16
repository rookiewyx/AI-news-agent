"""MCP discovery, tool invocation and ledger recovery over temporary fixtures."""
import asyncio
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from mcp.shared.memory import create_connected_server_and_client_session

from app.storage.store import Store
from app.tools.radar_mcp import make_server
from app.tools.research_tools import MAX_CALLS, MAX_EVIDENCE, ResearchTools, RetrievalScope, ToolResult, cite


class StructuredToolTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "papers.sqlite3")
        self.paper = self.store.find(demo=True, category="papers", limit=1)[0]
        self.ledger = Path(tmp.name) / "ledger.json"
        self.ledger.write_text(json.dumps({
            "database": str(self.store.path), "demo": True, "evidence": [], "trace": [],
            "scope": RetrievalScope(demo=True, category="papers").store_filters(),
        }), encoding="utf-8")

    def read(self):
        return json.loads(self.ledger.read_text(encoding="utf-8"))

    def test_protocol_publishes_strict_contracts_and_structured_errors(self):
        async def run():
            async with create_connected_server_and_client_session(make_server(self.ledger)) as client:
                definitions = {t.name: t for t in (await client.list_tools()).tools}
                self.assertEqual(set(definitions), {"search_news"})
                for name, tool in definitions.items():
                    self.assertTrue(tool.annotations.readOnlyHint)
                    self.assertFalse(tool.annotations.openWorldHint)
                    self.assertFalse(tool.inputSchema["additionalProperties"])
                    fields = tool.inputSchema["properties"]
                    self.assertEqual(set(fields), {"query", "days", "category"})
                    self.assertEqual(fields["days"]["default"], 7 if name == "search_news" else 0)
                    self.assertEqual(fields["days"]["maximum"], 365)
                    self.assertEqual(fields["query"]["maxLength"], 300)
                    self.assertEqual(tool.outputSchema, ToolResult.model_json_schema())
                cases = [
                    ({"days": True}, "invalid_arguments"),
                    ({"days": "3"}, "invalid_arguments"),
                    ({"demo": False, "query": "private-text"}, "invalid_arguments"),
                    ({"category": "engineering"}, "scope_conflict"),
                    ({"query": "private-text"}, "no_results"),
                    ({"query": "DeepSeek"}, "ok"),
                    ({}, "budget_exhausted"),
                ]
                for index, (arguments, expected) in enumerate(cases, 1):
                    result = await client.call_tool("search_news", arguments)
                    self.assertEqual(json.loads(result.content[0].text), result.structuredContent)
                    checked = ToolResult.model_validate(result.structuredContent)
                    self.assertEqual(checked.code, expected)
                    self.assertEqual(checked.remaining_calls, max(MAX_CALLS - index, 0))
                    self.assertEqual(result.isError, expected not in {"ok", "no_results"})
                    self.assertNotIn("private-text", result.content[0].text)
                    if expected == "ok":
                        self.assertEqual([row.number for row in checked.evidence], [1])
                        self.assertEqual(checked.evidence[0].category, "papers")
                    else:
                        self.assertFalse(checked.evidence)
                return [code for _, code in cases]

        expected = asyncio.run(run())
        ledger = self.read()
        self.assertEqual(ledger["calls"], MAX_CALLS)
        self.assertEqual([event["status"] for event in ledger["trace"]], expected)
        self.assertNotIn("private-text", json.dumps(ledger))
        self.assertTrue(all("ms" in event and "hits" in event for event in ledger["trace"]))

    def test_restart_keeps_budget_and_numbers_and_does_not_log_unknown_names(self):
        async def run():
            server = make_server(self.ledger)
            first = await server.call_tool("search_news", {"query": "DeepSeek"})
            self.assertEqual(first.structuredContent["evidence"][0]["number"], 1)
            restarted = make_server(self.ledger)
            other = await restarted.call_tool("search_news", {"query": "ReAct"})
            self.assertEqual(other.structuredContent["evidence"][0]["number"], 2)
            repeated = await restarted.call_tool("search_news", {"query": "DeepSeek"})
            self.assertEqual(repeated.structuredContent["evidence"], first.structuredContent["evidence"])
            unknown = await restarted.call_tool("untrusted-name", {})
            self.assertEqual(unknown.structuredContent["code"], "unknown_tool")
            self.assertEqual(unknown.structuredContent["remaining_calls"], MAX_CALLS - 4)

        asyncio.run(run())
        ledger = self.read()
        self.assertEqual(len(ledger["evidence"]), 2)
        self.assertEqual(len(ledger["trace"]), 4)
        self.assertNotIn("untrusted-name", json.dumps(ledger))

    def test_ledger_write_failure_does_not_return_or_reserve_a_citation(self):
        async def run():
            server = make_server(self.ledger)
            with patch.object(Path, "replace", side_effect=PermissionError("sensitive-path")):
                failed = await server.call_tool("search_news", {"query": "DeepSeek"})
            self.assertTrue(failed.isError)
            self.assertEqual(failed.structuredContent["code"], "ledger_error")
            self.assertEqual(failed.structuredContent["evidence"], [])
            self.assertNotIn("sensitive-path", failed.content[0].text)
            self.assertEqual(self.read()["evidence"], [])
            result = await server.call_tool("search_news", {"query": "ReAct"})
            self.assertEqual(result.structuredContent["evidence"][0]["number"], 1)

        asyncio.run(run())
        self.assertEqual([t["status"] for t in self.read()["trace"]], ["ledger_error", "ok"])
        self.assertEqual(len(self.read()["evidence"]), 1)

    def test_retryable_and_terminal_failures_are_distinct_and_redacted(self):
        store = Mock()
        tools = ResearchTools(store, True)
        locked = sqlite3.OperationalError("private-sql")
        locked.sqlite_errorcode = sqlite3.SQLITE_LOCKED | (1 << 8)
        store.find.side_effect = [locked, TimeoutError("private-timeout"), sqlite3.OperationalError("private-path")]
        for expected in ("store_busy", "store_busy", "store_error"):
            result = tools.execute("search_news", {"query": "private-query"})
            self.assertEqual(result.code, expected)
            self.assertEqual(result.retryable, expected == "store_busy")
            self.assertNotIn("private-", result.model_dump_json())
        self.assertNotIn("private-", json.dumps(tools.trace))
        tools.calls = MAX_CALLS - 1
        store.find.side_effect = TimeoutError()
        self.assertFalse(tools.execute("search_news", {}).retryable)

    def test_one_bad_record_rejects_the_whole_batch_without_consuming_citations(self):
        store = Mock()
        tools = ResearchTools(store, True)
        for field in ({"url": "javascript:invalid"}, {"saved": "false"}, {"published_at": "invalid"}):
            invalid = self.paper | {"url": "https://example.invalid/other"} | field
            store.find.return_value = [self.paper, invalid]
            self.assertEqual(tools.execute("search_news", {}).code, "invalid_output")
            self.assertEqual(tools.evidence, [])
        store.find.return_value = [self.paper | {"passage": {
            "text": "excerpt", "section": "Results", "article_id": self.paper["id"],
            "locator": "p1", "ordinal": 1, "format": "html", "revision": self.paper["revision"],
            "url": "https://arxiv.org/html/2000.12345v3#s1",
        }}]
        self.assertEqual(tools.execute("search_news", {}).code, "invalid_output")
        store.find.return_value = [self.paper, self.paper]
        result = tools.execute("search_news", {})
        self.assertEqual([record.number for record in result.evidence], [1])

    def test_evidence_limit_preserves_known_ids_and_stops_new_assignments(self):
        store = Mock()
        rows = [self.paper | {"url": f"https://example.invalid/{n}"} for n in range(MAX_EVIDENCE)]
        tools = ResearchTools(store, True, cite(rows))
        store.find.return_value = [self.paper]
        self.assertEqual(tools.execute("search_news", {}).code, "evidence_limit")
        store.find.return_value = [self.paper, rows[-1]]
        result = tools.execute("search_news", {})
        self.assertEqual([entry.number for entry in result.evidence], [MAX_EVIDENCE])
        self.assertEqual(len(tools.evidence), MAX_EVIDENCE)

    def test_malformed_input_never_reaches_storage(self):
        store = Mock()
        tools = ResearchTools(store, True, scope=RetrievalScope(saved=True, demo=None), allow_saved=True)
        for args in ({"query": "x" * 301}, {"days": 366}, {"days": -1}, {"query": "\x00"}, {"saved": True}, []):
            self.assertEqual(tools.execute("list_saved", args).code, "invalid_arguments")
        self.assertEqual(tools.calls, MAX_CALLS)
        store.find.assert_not_called()
