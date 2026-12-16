"""The host, MCP discovery and execution must agree on the same read capability."""
from dataclasses import FrozenInstanceError
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from app.security.governance import turn_tools
from app.security.tool_policy import TOOL_POLICIES, tool_risk
from app.storage.store import Store
from app.tools.radar_mcp import make_server
from app.tools.research_tools import ResearchTools, RetrievalScope


class ToolPolicyTests(unittest.TestCase):
    def test_registry_is_read_only_and_unknown_names_have_no_risk_class(self):
        self.assertEqual({name: tool_risk(name) for name in TOOL_POLICIES},
                         {"search_news": "public_read", "list_saved": "private_read"})
        with self.assertRaises(TypeError):
            TOOL_POLICIES["new"] = TOOL_POLICIES["search_news"]
        with self.assertRaises(FrozenInstanceError):
            TOOL_POLICIES["list_saved"].risk = "public_read"
        provider = ResearchTools(Mock(), True)
        for name in ("list_saved ", "mcp__radar__list_saved", "other", None, []):
            self.assertIsNone(tool_risk(name))
            self.assertEqual(provider.execute(name, {}).code, "unknown_tool")
        provider.store.find.assert_not_called()

    def test_only_local_calls_can_omit_scope_and_only_for_public_search(self):
        self.assertEqual(turn_tools("research", None, True), ())
        self.assertEqual(ResearchTools(Mock(), True).permissions, ("search_news",))
        self.assertEqual(ResearchTools(Mock(), "true").permissions, ())
        for mode in ("general", "snapshot", "unknown", None):
            self.assertEqual(turn_tools(mode, RetrievalScope(saved=True), True), ())

    def test_invalid_host_filters_deny_dispatch_before_accessing_store(self):
        for values in ({"demo": 0}, {"category": "other"}, {"days": True}, {"days": -1},
                       {"days": 366}, {"after": None}, {"before": "yesterday"},
                       {"after": "2026-06-01T00:00:00+08:00"},
                       {"after": "2026-06-02T00:00:00+00:00", "before": "2026-06-01T00:00:00+00:00"}):
            with self.subTest(values=values):
                scope = RetrievalScope(saved=True, **values)
                self.assertEqual(turn_tools("research", scope, True), ())
                provider = ResearchTools(Mock(), False, scope=scope, allow_saved=True)
                for name in TOOL_POLICIES:
                    self.assertEqual(provider.execute(name, {}).code, "permission_denied")
                provider.store.find.assert_not_called()


class McpToolPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_policy_controls_discovery_and_dispatch_after_ledger_load(self):
        with TemporaryDirectory() as temp:
            db = Store(Path(temp) / "data.sqlite3").path
            ledger = Path(temp) / "tools.json"
            cases = (
                (RetrievalScope(demo=True), False, ("search_news",)),
                (RetrievalScope(saved=True, demo=None), True, ("list_saved",)),
                (RetrievalScope(saved=True), False, ()),
                (RetrievalScope(saved=True, days="7"), True, ()),
            )
            for scope, approval, expected in cases:
                with self.subTest(scope=scope, approval=approval):
                    self.assertEqual(turn_tools("research", scope, approval), expected)
                    data = {"database": str(db), "demo": True, "evidence": [], "scope": scope.store_filters(),
                            "allow_saved": approval}
                    ledger.write_text(json.dumps(data), encoding="utf-8")
                    server = make_server(ledger)
                    server.provider.store.find = Mock(return_value=[])
                    visible = await server.list_tools()
                    self.assertEqual(tuple(tool.name for tool in visible), expected)
                    for tool in visible:
                        self.assertEqual(tool.description, TOOL_POLICIES[tool.name].description)
                        self.assertTrue(tool.annotations.readOnlyHint)
                        self.assertEqual(set(tool.inputSchema["properties"]), {"query", "category", "days"})
                        forged = await server.call_tool(tool.name, {"risk": "public_read"})
                        self.assertEqual(forged.structuredContent["code"], "invalid_arguments")
                    for name in TOOL_POLICIES:
                        result = await server.call_tool(name, {})
                        self.assertEqual(result.structuredContent["code"],
                                         "no_results" if name in expected else "permission_denied")
                    self.assertEqual(server.provider.store.find.call_count, len(expected))
                    if expected:
                        self.assertIs(server.provider.store.find.call_args.kwargs["saved"], scope.saved)
