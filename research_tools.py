"""Read-only Harness tools and citation numbering."""
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from time import perf_counter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from store import Store

MAX_CALLS = 6
MAX_EVIDENCE = 12
Category = Literal["", "models", "papers", "engineering"]
DESCRIPTIONS = {
    "search_news": "在本轮限定范围内检索资讯。使用简短技术关键词。days=0 表示不额外缩短时间范围。",
    "list_saved": "在本轮限定范围内检索用户收藏。days=0 表示不额外缩短时间范围。历史样例带 demo 标记。",
}


class SearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(default="", max_length=300)
    category: Category = ""
    days: int = Field(default=7, ge=0, le=365)


@dataclass(frozen=True)
class RetrievalScope:
    """Application-owned filters. Times use the same UTC [after, before) bounds as Store."""

    after: str = ""
    before: str = ""
    category: Category = ""
    saved: bool = False
    demo: bool | None = False
    days: int = 0

    def store_filters(self):
        return asdict(self)

    def narrow(self, args: SearchArgs, *, saved: bool) -> "RetrievalScope | None":
        if self.category and args.category and self.category != args.category:
            return None
        # Zero means no additional restriction. Keep both absolute bounds in the SQL.
        days = min((d for d in (self.days, args.days) if d), default=0)
        return replace(self, category=self.category or args.category, saved=self.saved or saved, days=days)

    def allows(self, article: dict) -> bool:
        """Recheck evidence before using it in a conclusion or a fallback."""
        if self.demo is not None and article.get("demo") != self.demo:
            return False
        if self.saved and not article.get("saved"):
            return False
        if self.category and article.get("category") != self.category:
            return False
        published = article.get("published_at")
        if self.after and (not published or published < self.after):
            return False
        if self.before and (not published or published >= self.before):
            return False
        if self.days and not self.demo:
            cutoff = datetime.now(timezone.utc) - timedelta(days=self.days)
            if not published or published < cutoff.isoformat(timespec="seconds"):
                return False
        return True


def cite(articles):
    fields = ("title", "url", "source", "summary", "published_at", "updated_at", "revision", "demo")
    return [
        {"number": index, "category": row.get("category", ""), "saved": bool(row.get("saved")),
         **{key: row[key] for key in fields},
         **({"passage": row["passage"]} if row.get("passage") else {})}
        for index, row in enumerate(articles, 1)
    ]


def _source_key(entry):
    # Two searches can surface different sections of the same paper.
    passage = entry.get("passage", {})
    return entry["url"], entry["demo"], entry.get("revision"), passage.get("ordinal")


@dataclass
class ResearchTools:
    store: Store
    demo: bool
    evidence: list[dict] = field(default_factory=list)
    calls: int = 0
    trace: list[dict] = field(default_factory=list)
    scope: RetrievalScope | None = field(default=None, kw_only=True)

    @property
    def search_days(self):
        # An implicit seven-day window would silently truncate e.g. "last week" or "my bookmarks".
        return 0 if self.scope and (self.scope.after or self.scope.before or self.scope.saved) else 7

    def call(self, name, arguments):
        start = perf_counter()
        if self.calls >= MAX_CALLS:
            return {"error": "已用完资讯工具调用预算，请用已找到的证据完成回答"}
        self.calls += 1
        saved = name == "list_saved"
        try:
            if name not in DESCRIPTIONS:
                raise ValueError("Unknown tool")
            args = SearchArgs.model_validate({"days": 0 if saved else self.search_days, **arguments})
        except (ValueError, TypeError, ValidationError):
            return {"error": "工具参数无效或工具未注册"}
        scope = self.scope or RetrievalScope(demo=None if saved else self.demo)
        allowed = scope.narrow(args, saved=saved)
        articles = self.store.find(query=args.query, limit=5, **allowed.store_filters()) if allowed else []
        known = {_source_key(entry): entry for entry in self.evidence}
        matches = []
        for row in articles:
            key = _source_key(row)
            entry = known.get(key)
            if not allowed.allows(entry or row):
                continue
            if not entry and len(self.evidence) < MAX_EVIDENCE:
                entry = {**cite([row])[0], "number": len(self.evidence) + 1}
                known[key] = entry
                self.evidence.append(entry)
            if entry:
                matches.append(entry)
        self.trace.append({"node": "工具调用", "ms": round((perf_counter() - start) * 1000), "tools": [name],
                           "hits": len(matches), "status": "ok" if allowed else "scope_conflict"})
        return {"evidence": matches}
