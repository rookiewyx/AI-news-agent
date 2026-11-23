"""Shared tools and citation numbering for both assistant runtimes."""
from dataclasses import dataclass, field
from time import perf_counter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from store import Store

MAX_CALLS = 6
MAX_EVIDENCE = 12
Category = Literal["", "models", "papers", "engineering"]
DESCRIPTIONS = {
    "search_news": "在前沿雷达资讯库检索。使用简短技术关键词。days=0 表示全量。",
    "list_saved": "检索用户收藏。days=0 表示全量。历史样例带 demo 标记。",
}


class SearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(default="", max_length=300)
    category: Category = ""
    days: int = Field(default=7, ge=0, le=365)


TOOLS = [
    {"type": "function", "function": {
        "name": name, "description": description, "parameters": SearchArgs.model_json_schema()
    }}
    for name, description in DESCRIPTIONS.items()
]


def cite(articles):
    fields = ("title", "url", "source", "summary", "published_at", "updated_at", "revision", "demo")
    return [
        {"number": index, **{key: row[key] for key in fields}}
        for index, row in enumerate(articles, 1)
    ]


@dataclass
class ResearchTools:
    store: Store
    demo: bool
    evidence: list[dict] = field(default_factory=list)
    calls: int = 0
    trace: list[dict] = field(default_factory=list)

    def call(self, name, arguments):
        start = perf_counter()
        if self.calls >= MAX_CALLS:
            return {"error": "已用完资讯工具调用预算，请用已找到的证据完成回答"}
        self.calls += 1
        try:
            if name not in DESCRIPTIONS:
                raise ValueError("Unknown tool")
            args = (SearchArgs.model_validate_json(arguments) if isinstance(arguments, str)
                    else SearchArgs.model_validate(arguments))
        except (ValueError, TypeError, ValidationError):
            return {"error": "工具参数无效或工具未注册"}
        saved = name == "list_saved"
        articles = self.store.find(demo=None if saved else self.demo, query=args.query, category=args.category,
                                   days=args.days, saved=saved, limit=5)
        known = {entry["url"]: entry for entry in self.evidence}
        matches = []
        for row in articles:
            entry = known.get(row["url"])
            if not entry and len(self.evidence) < MAX_EVIDENCE:
                entry = {**cite([row])[0], "number": len(self.evidence) + 1}
                known[row["url"]] = entry
                self.evidence.append(entry)
            if entry:
                matches.append(entry)
        self.trace.append({"node": "工具调用", "ms": round((perf_counter() - start) * 1000), "tools": [name]})
        return {"evidence": matches}
