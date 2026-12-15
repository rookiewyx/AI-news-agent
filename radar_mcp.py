"""Stdio MCP server for one DeepSeek Harness turn."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import anyio

from mcp.server.fastmcp import FastMCP
from research_tools import Category, DESCRIPTIONS, ResearchTools, RetrievalScope
from store import Store


def make_server(ledger_path: Path):
    inputs = json.loads(ledger_path.read_text(encoding="utf-8"))
    scope = RetrievalScope(**inputs["scope"]) if inputs.get("scope") is not None else None
    provider = ResearchTools(Store(Path(inputs["database"]), read_only=True), inputs["demo"], inputs["evidence"],
                             scope=scope)
    server = FastMCP("Frontier Radar")
    ledger_lock = asyncio.Lock()

    def call(name, query, category, days):
        result = provider.call(name, {"query": query, "category": category, "days": days})
        inputs.update(evidence=provider.evidence, trace=provider.trace)
        # Commit the citation IDs before the tool result is returned to the model.
        replacement = ledger_path.with_suffix(".tmp")
        replacement.write_text(json.dumps(inputs, ensure_ascii=False), encoding="utf-8")
        replacement.replace(ledger_path)
        return result

    @server.tool(description=DESCRIPTIONS["search_news"])
    async def search_news(query: str = "", category: Category = "", days: int = provider.search_days) -> dict:
        async with ledger_lock:
            return await anyio.to_thread.run_sync(call, "search_news", query, category, days)

    @server.tool(description=DESCRIPTIONS["list_saved"])
    async def list_saved(query: str = "", category: Category = "", days: int = 0) -> dict:
        async with ledger_lock:
            return await anyio.to_thread.run_sync(call, "list_saved", query, category, days)

    return server


if __name__ == "__main__":
    make_server(Path(sys.argv[1])).run(transport="stdio")
