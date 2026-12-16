"""Context budgeting across read-only tool calls and MCP ledger restarts."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app.agent.context_size import compact_json, estimate
from app.ingestion.catalog import Source, make_article
from app.storage.store import Store
from app.tools.radar_mcp import make_server
from app.tools.research_tools import ResearchTools, RetrievalScope, ToolResult, cite


def cost(entry):
    return estimate(compact_json(entry)) + 1


def public_citations(rows):
    return [{k: v for k, v in item.items() if k != "saved"} for item in cite(rows)]


class ToolContextTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "news.sqlite3")
        self.ledger = Path(folder.name) / "ledger.json"
        self.scope = RetrievalScope(category="models", after="2026-01-01T00:00:00+00:00")
        source = Source("fixture", "Fixture", "", "models")
        articles = [
            make_article(source, title, body, f"https://example.invalid/{title}", stamp)
            for title, body, stamp in [
                ("Orion", "长" * 500, "2026-01-03"),
                ("Cyrus", "短文", "2026-01-02"),
                ("Pluto", "短文", "2026-01-01"),
                ("Vega", "范围外", "2025-12-31"),
            ]
        ]
        self.store.refresh_report([({"key": "fixture", "state": "ok"}, articles)], 0, "fixture")
        self.large, self.small, self.old = self.store.find(**self.scope.store_filters())

    def start(self, evidence, **fields):
        self.ledger.write_text(json.dumps({
            "database": str(self.store.path), "demo": False, "scope": self.scope.store_filters(),
            "evidence": evidence, "trace": [], **fields,
        }), encoding="utf-8")
        return make_server(self.ledger)

    def read(self):
        return json.loads(self.ledger.read_text(encoding="utf-8"))

    async def search(self, server, **args):
        result = await server.call_tool("search_news", {"days": 0, **args})
        self.assertEqual(json.loads(result.content[0].text), result.structuredContent)
        return ToolResult.model_validate(result.structuredContent)

    async def test_skip_oversize_then_mix_new_and_reused_and_restart(self):
        initial, added = public_citations([self.old, self.small])
        room = cost(added)
        server = self.start([initial], context_remaining=room)
        rejected = await self.search(server, query="Orion")
        self.assertEqual(rejected.code, "context_limit")
        self.assertFalse(rejected.retryable)
        self.assertEqual(self.read()["evidence"], [initial])
        self.assertEqual(self.read()["context_remaining"], room)

        result = await self.search(server)
        self.assertEqual(result.reused_numbers, [1])
        self.assertEqual([r.model_dump(exclude_unset=True) for r in result.evidence], [added])
        ledger = self.read()
        self.assertEqual(ledger["evidence"], [initial, added])
        self.assertEqual(ledger["context_remaining"], 0)
        self.assertEqual(ledger["trace"][-1]["hits"], 2)
        self.assertEqual(ledger["trace"][-1]["reused"], 1)

        restarted = make_server(self.ledger)
        repeat = await self.search(restarted, query="Cyrus")
        self.assertEqual(repeat.code, "ok")
        self.assertEqual(repeat.reused_numbers, [2])
        self.assertFalse(repeat.evidence)
        self.assertEqual((await self.search(restarted, query="Orion")).code, "context_limit")
        self.assertEqual(self.read()["calls"], 4)
        self.assertEqual(self.read()["context_remaining"], 0)
        self.assertEqual(self.read()["evidence"], [initial, added])

    async def test_sparse_initial_numbers_are_reused_and_never_reassigned(self):
        _, initial, added = public_citations([self.large, self.small, self.old])
        server = self.start([initial], context_remaining=cost(added))
        self.assertEqual((await self.search(server, query="Cyrus")).reused_numbers, [2])
        self.assertEqual((await self.search(server, query="Pluto")).evidence[0].number, 3)
        self.assertEqual(self.read()["evidence"], [initial, added])
        self.assertEqual(self.read()["context_remaining"], 0)

    async def test_restart_preserves_partial_balance_one_unit_short(self):
        first, second = public_citations([self.small, self.old])
        remaining = cost(second) - 1
        server = self.start([], context_remaining=cost(first) + remaining)
        self.assertEqual((await self.search(server, query="Cyrus")).code, "ok")
        restarted = make_server(self.ledger)
        self.assertEqual(restarted.provider.context_remaining, remaining)
        self.assertEqual((await self.search(restarted, query="Pluto")).code, "context_limit")
        self.assertEqual(self.read()["context_remaining"], remaining)
        self.assertEqual(self.read()["evidence"], [first])

    async def test_failed_commit_restores_budget_and_citation_for_retry(self):
        initial, added = public_citations([self.old, self.small])
        room = cost(added)
        server = self.start([initial], context_remaining=room)
        before = self.read()
        with patch.object(Path, "replace", side_effect=PermissionError("private path")):
            failure = await self.search(server, query="Cyrus")
        self.assertEqual(failure.code, "ledger_error")
        self.assertNotIn("private path", failure.model_dump_json())
        self.assertEqual(self.read(), before)
        self.assertEqual(server.provider.evidence, [initial])
        self.assertEqual(server.provider.context_remaining, room)
        self.assertEqual(server.inputs["context_remaining"], room)
        retry = await self.search(server, query="Cyrus")
        self.assertEqual([row.number for row in retry.evidence], [2])
        self.assertEqual(self.read()["context_remaining"], 0)
        self.assertEqual(self.read()["evidence"], [initial, added])

    async def test_caller_cannot_expand_scope_or_budget_for_known_evidence(self):
        initial = cite([self.small])[0] | {"published_at": "2025-12-31T00:00:00+00:00"}
        server = self.start([initial], context_remaining=1000)
        for args, code in [
            ({"category": "papers"}, "scope_conflict"),
            ({"context_remaining": 5000}, "invalid_arguments"),
            ({"query": "Vega"}, "no_results"),
            ({"query": "Cyrus"}, "no_results"),
        ]:
            self.assertEqual((await self.search(server, **args)).code, code)
        self.assertEqual(self.read()["context_remaining"], 1000)
        self.assertEqual(self.read()["scope"], self.scope.store_filters())
        self.assertEqual(self.read()["evidence"], [initial])

    async def test_legacy_ledger_returns_full_repeats(self):
        initial = cite([self.large])
        server = self.start(initial)
        result = await self.search(server, query="Orion")
        self.assertEqual(result.model_dump(exclude_unset=True)["evidence"], public_citations([self.large]))
        self.assertNotIn("reused_numbers", result.model_dump(exclude_unset=True))
        self.assertNotIn("context_remaining", self.read())
        self.assertEqual(self.read()["evidence"], initial)

    def test_invalid_batch_is_atomic_and_duplicate_rows_only_cost_once(self):
        room = 1000
        tools = ResearchTools(self.store, False, scope=self.scope, context_remaining=room)
        with patch.object(self.store, "find", return_value=[self.small, self.old | {"title": ""}]):
            self.assertEqual(tools.execute("search_news", {}).code, "invalid_output")
        self.assertEqual(tools.context_remaining, room)
        self.assertFalse(tools.evidence)
        with patch.object(self.store, "find", return_value=[self.small, self.small]):
            result = tools.execute("search_news", {})
        self.assertFalse(result.reused_numbers)
        self.assertEqual([row.number for row in result.evidence], [1])
        self.assertEqual(tools.context_remaining, room - cost(public_citations([self.small])[0]))
