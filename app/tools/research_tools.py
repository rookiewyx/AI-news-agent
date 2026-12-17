"""Read-only research tools and citation numbering."""
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
import sqlite3
from time import perf_counter
from types import MappingProxyType
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.agent.context_size import compact_json, estimate
from app.ingestion.catalog import normalize_url
from app.ingestion.paper_text import CHUNK_SIZE
from app.retrieval.evidence_guard import guard_rows
from app.retrieval.retrieval_policy import ranked_hybrid
from app.security.content import risky_evidence
from app.security.tool_policy import TOOL_POLICIES, granted_tools, tool_risk
from app.storage.store import Store

MAX_CALLS = 6
MAX_EVIDENCE = 12
PAGE_SIZE = 5
Category = Literal["", "models", "papers", "engineering"]
DESCRIPTIONS = MappingProxyType({name: rule.description for name, rule in TOOL_POLICIES.items()})


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SearchArgs(_Contract):
    query: str = Field(default="", max_length=300, pattern=r"^[^\x00]*$")
    category: Category = ""
    days: int = Field(default=7, ge=0, le=365)


class SearchBatch(_Contract):
    """Private runtime provenance. Never include query arguments in model responses or traces."""
    args: SearchArgs
    semantic: bool = False
    numbers: list[Annotated[int, Field(ge=1, le=MAX_EVIDENCE)]] = Field(min_length=1, max_length=PAGE_SIZE)


class Passage(_Contract):
    article_id: str = Field(min_length=1)
    ordinal: int = Field(ge=1)
    section: str
    locator: str
    text: str = Field(min_length=1, max_length=CHUNK_SIZE)
    url: str = Field(pattern=r"^https://arxiv\.org/(html|pdf)/")
    revision: int = Field(ge=0)
    format: Literal["html", "pdf"]


class Evidence(_Contract):
    number: int = Field(ge=1, le=MAX_EVIDENCE)
    title: str = Field(min_length=1)
    url: str
    source: str
    summary: str
    published_at: str | None
    updated_at: str | None
    revision: int = Field(ge=0)
    category: Category
    # Only present in authorized bookmark results. Public wire data uses exclude_unset.
    saved: bool = False
    demo: bool
    passage: Passage | None = None

    @field_validator("url")
    @classmethod
    def public_url(cls, url):
        if not normalize_url(url):
            raise ValueError("Invalid article URL")
        return url

    @field_validator("published_at", "updated_at")
    @classmethod
    def check_timestamp(cls, value):
        if value is not None and datetime.fromisoformat(value).tzinfo is None:
            raise ValueError("Article timestamps must include a timezone")
        return value

    @model_validator(mode="after")
    def check_passage(self):
        if self.passage:
            passage = self.passage
            base = self.url.replace("/abs/", f"/{passage.format}/")
            link = passage.url.partition("#")[0]
            if self.category != "papers" or passage.revision != self.revision:
                raise ValueError("Mismatched paper revision")
            if self.revision:
                valid = link == f"{base}v{self.revision}"
            else:
                # An unversioned feed may resolve to the same paper with a version.
                valid = link == base or (link.startswith(base + "v") and link[len(base) + 1:].isdigit())
            if not valid:
                raise ValueError("Mismatched paper URL")
        return self


ToolCode = Literal["ok", "no_results", "scope_conflict", "invalid_arguments", "unknown_tool",
                   "budget_exhausted", "evidence_limit", "store_busy", "store_error",
                   "invalid_output", "ledger_error", "context_limit", "permission_denied", "untrusted_content"]
ERRORS = {
    "permission_denied": "本轮未授权此工具，请使用已提供的资料",
    "untrusted_content": "资料含疑似指令或敏感信息，已隔离，请使用其他证据",
    "scope_conflict": "工具参数与本轮限定范围冲突",
    "invalid_arguments": "参数不符合工具定义，请检查字段、类型与取值范围",
    "unknown_tool": "工具未注册",
    "budget_exhausted": "已用完资讯工具调用预算，请用已找到的证据完成回答",
    "evidence_limit": "已达到本轮证据上限，请使用已有证据",
    "context_limit": "剩余上下文不足以加入完整资料，请使用本轮已有证据",
    "store_busy": "检索暂时超时或数据库正忙",
    "store_error": "本地检索不可用",
    "invalid_output": "返回的资料未通过结构校验",
    "ledger_error": "证据编号未能保存，本次结果不可引用",
}


class ToolResult(_Contract):
    code: ToolCode
    evidence: list[Evidence] = Field(max_length=PAGE_SIZE)
    reused_numbers: list[Annotated[int, Field(ge=1, le=MAX_EVIDENCE)]] = Field(default_factory=list, max_length=PAGE_SIZE)
    error: str | None
    retryable: bool
    remaining_calls: int = Field(ge=0, le=MAX_CALLS)

    @model_validator(mode="after")
    def check_result(self):
        numbers = [r.number for r in self.evidence] + self.reused_numbers
        if bool(numbers) != (self.code == "ok") or self.error != ERRORS.get(self.code):
            raise ValueError("Inconsistent tool result")
        if self.retryable != (self.code == "store_busy" and self.remaining_calls > 0):
            raise ValueError("Inconsistent retry flag")
        if len(numbers) > PAGE_SIZE or len(set(numbers)) != len(numbers):
            raise ValueError("Duplicate evidence number")
        return self


def is_retryable_store_error(exc: Exception) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    # Extended SQLite codes use the low byte for the primary result code.
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return str(exc).lower() in {"database is locked", "database table is locked", "database is busy"}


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
        if self.saved and article.get("saved") is not True:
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


def _valid_tool_scope(scope: RetrievalScope) -> bool:
    """A reconstructed ledger must use the same strict filters as a host query."""
    if not isinstance(scope, RetrievalScope) or scope.category not in get_args(Category):
        return False
    if type(scope.demo) is not bool and not (scope.saved is True and scope.demo is None):
        return False
    if type(scope.days) is not int or not 0 <= scope.days <= 365:
        return False
    # Store compares UTC timestamps lexically. Require the host's canonical encoding.
    for bound in (scope.after, scope.before):
        if not isinstance(bound, str):
            return False
        if bound:
            try:
                stamp = datetime.fromisoformat(bound)
            except ValueError:
                return False
            if stamp.tzinfo != timezone.utc or stamp.isoformat(timespec="seconds") != bound:
                return False
    return not (scope.after and scope.before and scope.before <= scope.after)


def allowed_tools(scope: RetrievalScope | None, allow_saved: bool = False, *, mode: str = "research") -> tuple[str, ...]:
    """Legacy local callers without a scope have public access only."""
    if scope is not None and not _valid_tool_scope(scope):
        return ()
    return granted_tools(mode, saved=scope.saved if scope is not None else False, approved=allow_saved)


def cite(articles):
    fields = ("title", "url", "source", "summary", "published_at", "updated_at", "revision", "demo")
    return [
        {"number": index, "category": row.get("category", ""), "saved": row.get("saved", False),
         **{key: row[key] for key in fields},
         **({"passage": row["passage"]} if row.get("passage") else {})}
        for index, row in enumerate(articles, 1)
    ]


def model_evidence(entry: dict, *, include_saved: bool = False) -> dict:
    """Omit bookmark membership on all public paths without editing local citations."""
    visible = dict(entry)
    if include_saved is not True:
        visible.pop("saved", None)
    return visible


def _source_key(entry):
    # Two searches can surface different sections of the same paper.
    passage = entry.get("passage") or {}
    return entry["url"], entry["demo"], entry.get("revision"), passage.get("ordinal")


@dataclass
class ResearchTools:
    store: Store
    demo: bool
    evidence: list[dict] = field(default_factory=list)
    calls: int = 0
    trace: list[dict] = field(default_factory=list)
    scope: RetrievalScope | None = field(default=None, kw_only=True)
    allow_saved: bool = field(default=False, kw_only=True)
    saved_target: str = field(default="", kw_only=True, repr=False)
    batches: list[dict] = field(default_factory=list, kw_only=True, repr=False)
    limit: int = field(default=MAX_CALLS, kw_only=True)
    context_remaining: int | None = field(default=None, kw_only=True)

    def __post_init__(self):
        if not isinstance(self.saved_target, str):
            raise ValueError("Invalid bookmark target")
        if self.context_remaining is not None and (type(self.context_remaining) is not int or self.context_remaining < 0):
            raise ValueError("Invalid context budget")
        if type(self.limit) is not int or not 0 <= self.limit <= MAX_CALLS:
            raise ValueError("Invalid tool limit")
        if type(self.calls) is not int or not 0 <= self.calls <= self.limit:
            raise ValueError("Invalid spent tool budget")

    @property
    def search_days(self):
        # An implicit seven-day window would silently truncate e.g. "last week" or "my bookmarks".
        return 0 if self.scope and (self.scope.after or self.scope.before or self.scope.saved) else 7

    @property
    def permissions(self) -> tuple[str, ...]:
        scope = self.scope if self.scope is not None else RetrievalScope(demo=self.demo)
        return allowed_tools(scope, self.allow_saved)

    def definitions(self):
        """Both MCP and native runtimes advertise only host-authorized capabilities."""
        for name in self.permissions:
            schema = SearchArgs.model_json_schema()
            schema["properties"]["days"]["default"] = self.search_days
            yield {"name": name, "description": DESCRIPTIONS[name], "parameters": schema}

    def _result(self, code: ToolCode, matches=(), reused=()) -> ToolResult:
        remaining = self.limit - self.calls
        return ToolResult(code=code, evidence=list(matches), error=ERRORS.get(code),
                          **({"reused_numbers": reused} if reused else {}),
                          retryable=code == "store_busy" and remaining > 0, remaining_calls=remaining)

    def ledger_failure(self, prior_count: int) -> ToolResult:
        del self.evidence[prior_count:]
        result = self._result("ledger_error")
        self.trace[-1].update(status=result.code, hits=0, reused=0, retryable=False)
        return result

    def execute(self, name: str, arguments: dict) -> ToolResult:
        """Use one validation and accounting path for local and stdio calls."""
        start = perf_counter()
        trace = {"node": "工具调用", "quarantined": 0,
                 "tools": [name] if tool_risk(name) is not None else []}
        result = self._execute(name, arguments, trace)
        trace.update(ms=round((perf_counter() - start) * 1000), status=result.code,
                     hits=len(result.evidence) + len(result.reused_numbers), reused=len(result.reused_numbers),
                     retryable=result.retryable, remaining_calls=result.remaining_calls)
        # A client that keeps calling after exhaustion must not grow the ledger.
        if len(self.trace) <= self.limit:
            self.trace.append(trace)
        return result

    def call(self, name, arguments):
        """Compatibility view for the original in-process dictionary API."""
        result = self.execute(name, arguments)
        if result.error and result.code != "scope_conflict":
            return {"error": result.error}
        return {"evidence": [entry.model_dump(exclude_unset=True) for entry in result.evidence],
                **({"reused_numbers": result.reused_numbers} if result.reused_numbers else {})}

    def _execute(self, name, arguments, trace):
        if self.calls >= self.limit:
            return self._result("budget_exhausted")
        self.calls += 1
        if tool_risk(name) is None:
            return self._result("unknown_tool")
        if name not in self.permissions:
            return self._result("permission_denied")
        if not isinstance(arguments, dict):
            return self._result("invalid_arguments")
        scope = self.scope or RetrievalScope(demo=self.demo)
        saved = scope.saved
        try:
            args = SearchArgs.model_validate({"days": self.search_days, **arguments})
        except ValidationError:
            return self._result("invalid_arguments")
        allowed = scope.narrow(args, saved=saved)
        if not allowed:
            return self._result("scope_conflict")
        try:
            signals = {}
            options = {"diagnostics": signals} if not saved and getattr(self.store, "vector_index", None) else {}
            articles = self.store.find(query=args.query, limit=PAGE_SIZE, **options, **allowed.store_filters())
        except Exception as exc:
            # Never forward driver errors, paths or input fragments to MCP clients.
            return self._result("store_busy" if is_retryable_store_error(exc) else "store_error")
        try:
            semantic = ranked_hybrid(signals)
            rows = guard_rows(args.query, articles, signals, reserve_and_fill=PAGE_SIZE if semantic else 0)
            if saved and self.saved_target:
                # A model may refine the query, never replace the user's approved target.
                rows = guard_rows(self.saved_target, rows)
            prior = len(self.evidence)
            result = self._collect(rows, allowed, trace)
            if len(self.evidence) > prior:
                numbers = [item.number for item in result.evidence] + result.reused_numbers
                self.batches.append(SearchBatch(args=args, numbers=numbers, semantic=semantic).model_dump(exclude_defaults=True))
            return result
        except (KeyError, ValueError, TypeError, AttributeError):
            return self._result("invalid_output")

    def _collect(self, articles, allowed, trace):
        # Stage additions until the complete response validates. A malformed second
        # record must not consume the first citation number.
        known = {_source_key(entry): entry for entry in self.evidence}
        last_number = max((entry["number"] for entry in self.evidence), default=0)
        matches, additions, reused = [], [], []
        room = self.context_remaining
        empty_code = "no_results"
        for row in articles:
            key = _source_key(row)
            entry = known.get(key)
            if not allowed.allows(row) or (entry and not allowed.allows(entry)):
                continue
            if risky_evidence(row) or (entry and risky_evidence(entry)):
                trace["quarantined"] += 1
                continue
            if type(row.get("saved", False)) is not bool:
                raise ValueError("Invalid bookmark metadata")
            if room is not None and entry and entry["number"] <= last_number:
                if entry["number"] not in reused:
                    reused.append(entry["number"])
                continue
            if not entry:
                number = last_number + len(additions) + 1
                if number > MAX_EVIDENCE:
                    empty_code = "evidence_limit"
                    continue
                entry = model_evidence(cite([row])[0], include_saved=allowed.saved)
                entry["number"] = number
                if room is not None:
                    cost = estimate(compact_json(entry)) + 1
                    if cost > room:
                        empty_code = "context_limit"
                        continue
                    room -= cost
                known[key] = entry
                additions.append(entry)
            else:
                # Older ledgers may still contain membership on repeated citations.
                entry = model_evidence(entry, include_saved=allowed.saved)
            if entry not in matches:
                matches.append(entry)
        if not matches and not reused:
            return self._result("untrusted_content" if trace["quarantined"] else empty_code)
        result = self._result("ok", matches, reused)
        self.evidence.extend(additions)
        self.context_remaining = room
        return result
