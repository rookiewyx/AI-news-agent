"""Stdio MCP server for one DeepSeek Harness turn."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys

import anyio
from mcp import types
from mcp.server.fastmcp import FastMCP

# Harness starts this file with -I in a fresh temporary working directory.
# Resolve the installed application from this script, never from that directory.
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.agent.context_size import compact_json
from app.storage.store import Store
from app.tools.research_tools import (
    MAX_CALLS, ResearchTools, RetrievalScope, ToolResult,
)


class RadarServer(FastMCP):
    """Use the same strict contracts for discovery, validation and tool responses."""

    def __init__(self, ledger_path: Path):
        super().__init__("Frontier Radar")
        self.ledger_path = ledger_path
        self.ledger_lock = asyncio.Lock()
        self.inputs = json.loads(ledger_path.read_text(encoding="utf-8"))
        inputs = self.inputs
        scope = RetrievalScope(**inputs["scope"]) if inputs.get("scope") is not None else None
        # A restarted stdio process within this same turn inherits the spent budget.
        self.provider = ResearchTools(Store(Path(inputs["database"]), read_only=True), inputs["demo"],
                                      inputs["evidence"], calls=inputs.get("calls", 0),
                                      trace=inputs.get("trace", []), scope=scope, batches=inputs.get("batches", []),
                                      allow_saved=inputs.get("allow_saved", False),
                                      saved_target=inputs.get("saved_target", ""),
                                      limit=inputs.get("tool_limit", MAX_CALLS),
                                      context_remaining=inputs.get("context_remaining"))

    async def list_tools(self) -> list[types.Tool]:
        definitions = []
        for tool in self.provider.definitions():
            definitions.append(types.Tool(
                name=tool["name"], description=tool["description"], inputSchema=tool["parameters"], outputSchema=ToolResult.model_json_schema(),
                annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
            ))
        return definitions

    def _execute(self, name, arguments):
        prior_count = len(self.provider.evidence)
        prior_tokens = self.provider.context_remaining
        prior_batches = len(self.provider.batches)
        result = self.provider.execute(name, arguments)
        self.inputs.update(evidence=self.provider.evidence, trace=self.provider.trace, calls=self.provider.calls,
                           batches=self.provider.batches)
        if prior_tokens is not None:
            self.inputs["context_remaining"] = self.provider.context_remaining
        # Refuse references that the caller would not find in the citation ledger.
        replacement = self.ledger_path.with_suffix(".tmp")
        try:
            replacement.write_text(json.dumps(self.inputs, ensure_ascii=False), encoding="utf-8")
            replacement.replace(self.ledger_path)
        except OSError:
            del self.provider.batches[prior_batches:]
            self.provider.context_remaining = prior_tokens
            if prior_tokens is not None:
                self.inputs["context_remaining"] = prior_tokens
            return self.provider.ledger_failure(prior_count)
        return result

    async def call_tool(self, name: str, arguments: dict) -> types.CallToolResult:
        # Validate the original JSON object before any argument coercion. Invalid
        # calls consume budget and receive the same redacted response schema.
        async with self.ledger_lock:
            result = await anyio.to_thread.run_sync(self._execute, name, arguments)
        body = result.model_dump(mode="json", exclude_unset=True)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=compact_json(body))],
            structuredContent=body,
            isError=result.error is not None,
        )


def make_server(ledger_path: Path):
    return RadarServer(ledger_path)


if __name__ == "__main__":
    make_server(Path(sys.argv[1])).run(transport="stdio")
