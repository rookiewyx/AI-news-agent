"""Model authority is derived from the host's mode, original filters and current approval."""
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from app.security.tool_policy import TOOL_POLICIES, ToolRisk
from app.tools.research_tools import MAX_CALLS, RetrievalScope, ToolCode, allowed_tools, model_evidence


def turn_tools(mode: str, scope: RetrievalScope | None, approved: bool) -> tuple[str, ...]:
    # Unlike the legacy local tool API, model calls require an explicit scope.
    return allowed_tools(scope, approved, mode=mode) if scope is not None else ()


class Quarantined(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, validate_assignment=True)
    history: int = Field(default=0, ge=0)
    memory: int = Field(default=0, ge=0)
    evidence: int = Field(default=0, ge=0)


class SecurityUsage(BaseModel):
    """Only fixed tool identifiers and counters may reach checkpoints or the browser."""
    model_config = ConfigDict(extra="forbid", strict=True, validate_assignment=True)
    tools: list[Literal["search_news", "list_saved"]] = Field(default_factory=list, max_length=1)
    tool_risk: ToolRisk | None = None
    masked_input: int = Field(default=0, ge=0)
    masked_output: int = Field(default=0, ge=0)
    saved_scope: bool = False
    saved_approved: bool = False
    quarantined: Quarantined = Field(default_factory=Quarantined)
    denied: int = Field(default=0, ge=0)


def model_sources(evidence: list[dict], *, saved: bool) -> list[dict]:
    # The public index can also contain a bookmarked article. Its membership is private.
    return [model_evidence(row, include_saved=saved) for row in evidence]


def audit_tools(trace: list[dict]) -> list[dict]:
    """Only publish the known MCP event fields, including on an interrupted turn."""
    events = []
    for item in trace[:MAX_CALLS + 1]:
        if not isinstance(item, dict) or item.get("status") not in get_args(ToolCode):
            continue
        names = item.get("tools")
        tools = [name for name in TOOL_POLICIES if isinstance(names, list) and name in names]
        event = {"node": "工具调用", "status": item["status"], "tools": tools}
        for key in ("hits", "reused", "remaining_calls", "ms", "quarantined"):
            if type(item.get(key)) is int and item[key] >= 0:
                event[key] = item[key]
        if type(item.get("retryable")) is bool:
            event["retryable"] = item["retryable"]
        events.append(event)
    return events
