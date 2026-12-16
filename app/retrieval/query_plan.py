"""Build one immutable query plan for both initial search and subsequent tools."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re

from app.ingestion.catalog import SHANGHAI, TOPICS
from app.retrieval.evidence_guard import WORD, guard_rows, requirements
from app.tools.research_tools import RetrievalScope

FOLLOWUP = re.compile(r"^(它|这个|这篇|这些|再|那|其中|上一|前面)|\b(?:it|that paper|those|the previous)\b", re.I)
OLD_CITATION = re.compile(r"[\[［]\s*\d+\s*[\]］]")
DAYS = re.compile(r"(?:近|最近|过去)\s*(\d{1,3})\s*天")
DATE_INTENT = re.compile(r"今天|今日|昨天|昨日|本周|上周|最近|近期|最新|近\s*\d+\s*天|过去\s*\d+\s*天")
BROWSE = re.compile(
    r"(?:(?:今天|今日|昨天|昨日|本周|上周|最近|近期|最新|(?:近|最近|过去)\s*\d+\s*天)"
    r"(?:的|有|有哪些|有什么)?(?:新)?(?:进展|论文|模型发布|工程动态|动态|资讯|更新)"
    r"|(?:查看|看)?(?:我的)?收藏)[？?。 ]*"
)
# Calibrated on the bilingual local probe set. Only applies when BM25 has zero hits.
DENSE_ONLY_MAX_DISTANCE = 0.54


@dataclass(frozen=True)
class QueryPlan:
    lexical: str
    semantic: str
    scope: RetrievalScope

    target: str = ""

    def search(self, store, *, hybrid=True, diagnostics=None, limit=5, guard=True):
        stats = diagnostics if diagnostics is not None else {}
        rows = store.find(**self.scope.store_filters(), query=self.lexical, dense_query=self.semantic,
                          dense_only_max_distance=DENSE_ONLY_MAX_DISTANCE, hybrid=hybrid,
                          limit=limit, diagnostics=stats)
        return self.screen(rows, stats) if guard else rows

    def screen(self, rows, stats):
        return guard_rows(self.target or self.semantic, rows, stats)


def _days(text):
    match = DAYS.search(text)
    return min(int(match[1]), 365) if match else (7 if DATE_INTENT.search(text) else 0)


def search_intent(question: str) -> tuple[str, str, int, bool]:
    q = question.lower().strip()
    saved = any(word in q for word in ("收藏", "bookmarks", "saved"))
    category = next((key for key, words in (
        ("papers", ("论文", "papers")), ("models", ("模型发布", "model releases")),
        ("engineering", ("工程动态", "开源工具", "框架更新")),
    ) if any(word in q for word in words)), "")
    keywords = [name for name, aliases in TOPICS.items()
                if name.lower() in q or any(
                    re.search(r"\b" + re.escape(alias) + r"\b", q) if alias.isascii() else alias in q
                    for alias in aliases
                )]
    entities = re.findall(r"[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*", question)
    browse = BROWSE.fullmatch(q) or (saved and re.fullmatch(
        r"(?:今天|今日|昨天|昨日|本周|上周|最近|近期|最新)?(?:的)?(?:我|我的)?收藏(?:里|中)?(?:的)?"
        r"(?:论文|模型发布|工程动态)?(?:有哪些|有什么)?[？?。 ]*", q))
    query = " ".join(dict.fromkeys([*keywords, *entities])) if keywords else ("" if browse else question)
    return query, category, _days(q), saved


def _window(text, now):
    """Half-open UTC interval anchored once per turn, with Shanghai calendar boundaries."""
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if "上周" in text or "本周" in text:
        monday = today - timedelta(days=today.weekday())
        start = monday - timedelta(days=7) if "上周" in text else monday
        end = monday if "上周" in text else today + timedelta(days=1)
    elif re.search(r"昨天|昨日", text):
        start, end = today - timedelta(days=1), today
    elif re.search(r"今天|今日", text):
        start, end = today, today + timedelta(days=1)
    else:
        days = _days(text)
        if not days:
            return "", ""
        start, end = now - timedelta(days=days), now + timedelta(seconds=1)
    return tuple(x.astimezone(timezone.utc).isoformat(timespec="seconds") for x in (start, end))


def plan_query(request, demo, *, rewritten="", now=None):
    current = request.question.strip()
    previous = ""
    if FOLLOWUP.search(current):
        previous = next((item.content for item in reversed(request.history) if item.role == "user"), "")
    full = OLD_CITATION.sub("", f"{previous} {current}").strip()
    lexical, category, _, saved = search_intent(full)
    if previous:
        category = search_intent(current)[1] or category
    # A generated rewrite may supply search text, never permissions or a wider time window.
    time_text = current if DATE_INTENT.search(current) else full
    after, before = ("", "") if demo and not saved else _window(
        time_text, now.astimezone(SHANGHAI) if now else datetime.now(SHANGHAI))
    scope = RetrievalScope(after=after, before=before, category=category, saved=saved,
                           demo=None if saved else demo)
    # An explicit new version in a follow-up supersedes the previous one.
    # Never let a generated rewrite remove the user's original target.
    target = full if lexical else ""
    if previous and requirements(current).versions:
        old = requirements(previous)
        subjects = [word for word in WORD.findall(previous) if word.lower() in old.names]
        target = " ".join([*subjects, current])
    return QueryPlan(rewritten or lexical, rewritten or (full if lexical else ""), scope, target)
