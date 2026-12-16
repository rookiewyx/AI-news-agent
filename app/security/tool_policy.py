"""Immutable, host-owned policy for the two read-only research tools."""
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal


ToolRisk = Literal["public_read", "private_read"]


@dataclass(frozen=True, slots=True)
class ToolPolicy:
    risk: ToolRisk
    description: str

    def permits(self, *, saved: bool, approved: bool) -> bool:
        # The risk class determines both the required scope and the approval.
        if type(saved) is not bool or type(approved) is not bool:
            return False
        if self.risk == "public_read":
            return not saved
        if self.risk == "private_read":
            return saved and approved
        return False


TOOL_POLICIES = MappingProxyType({
    "search_news": ToolPolicy(
        "public_read", "在本轮限定范围内检索资讯。使用简短技术关键词。days=0 表示不额外缩短时间范围。",
    ),
    "list_saved": ToolPolicy(
        "private_read", "在本轮限定范围内检索用户收藏。days=0 表示不额外缩短时间范围。历史样例带 demo 标记。",
    ),
})


def tool_risk(name: str) -> ToolRisk | None:
    rule = TOOL_POLICIES.get(name) if isinstance(name, str) else None
    return rule.risk if rule else None


def granted_tools(mode: str, *, saved: bool, approved: bool) -> tuple[str, ...]:
    """Shared by the host, MCP discovery and dispatch. Reject truthy substitutes."""
    if not isinstance(mode, str) or mode != "research":
        return ()
    return tuple(name for name, rule in TOOL_POLICIES.items() if rule.permits(saved=saved, approved=approved))
