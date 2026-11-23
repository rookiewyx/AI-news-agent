"""SQLite persistence, full-text retrieval, and digest ranking."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import logging
import re
import sqlite3

from catalog import ARXIV_SOURCE, SHANGHAI, SOURCES, TOPICS, Source, make_article
from collection_schedule import advance, is_due
from retrieval import chinese_terms, reciprocal_rank, segmented
from vector_index import DENSE_CANDIDATES, SCHEMA as VECTOR_SCHEMA, VectorIndex

SCHEMA = """
PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS articles (
    id TEXT PRIMARY KEY, title_key TEXT NOT NULL, title TEXT NOT NULL, summary TEXT NOT NULL,
    url TEXT NOT NULL, published_at TEXT, source TEXT NOT NULL, category TEXT NOT NULL,
    topics TEXT NOT NULL, demo INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT, UNIQUE(demo, title_key)
);
CREATE INDEX IF NOT EXISTS articles_date ON articles(demo, published_at DESC);
CREATE VIRTUAL TABLE IF NOT EXISTS article_search USING fts5(id UNINDEXED, title, summary, topics);
CREATE TABLE IF NOT EXISTS bookmarks (article_id TEXT PRIMARY KEY REFERENCES articles(id));
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, time TEXT NOT NULL, details TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_progress (
    key TEXT PRIMARY KEY, day TEXT NOT NULL, attempts INTEGER NOT NULL,
    last_success_at TEXT, retry_at TEXT, status TEXT NOT NULL
);
"""

DEMO = (
    ("OpenAI", "models", "GPT-5：统一快速回答和深度推理",
     "OpenAI 介绍由高效模型、深度推理模型和实时路由器组成的 GPT-5，并公布编程、工具调用和多模态评测。", 
     "https://openai.com/index/introducing-gpt-5/", "2025-08-07"),
    ("OpenAI", "models", "gpt-oss：开放权重的推理模型",
     "OpenAI 发布 gpt-oss-120b 和 gpt-oss-20b，文章涉及权重开放、推理强度、工具使用和本地部署条件。", 
     "https://openai.com/index/introducing-gpt-oss/", "2025-08-05"),
    ("arXiv", "papers", "DeepSeek-R1：用强化学习提升大模型推理能力",
     "论文报告了 DeepSeek-R1-Zero、DeepSeek-R1 以及蒸馏实验，涉及强化学习、冷启动数据和推理基准。", 
     "https://arxiv.org/abs/2501.12948", "2025-01-22"),
    ("Hugging Face", "engineering", "smolagents：轻量级 Agent 工具框架",
     "Hugging Face 介绍 smolagents 的 Agent 循环、工具封装和模型适配，并讨论代码形式的工具动作。", 
     "https://huggingface.co/blog/smolagents", "2024-12-31"),
    ("Anthropic", "engineering", "Building effective agents：从工作流到自主 Agent",
     "Anthropic 总结了路由、并行、编排与评估等模式，并给出了选择工作流或自主 Agent 的工程判断。", 
     "https://www.anthropic.com/research/building-effective-agents", "2024-12-19"),
    ("arXiv", "papers", "ReAct：在语言模型中交错推理与行动",
     "作者把语言推理轨迹和任务动作放在同一个流程中，研究模型如何用外部信息更新计划和回答问题。", 
     "https://arxiv.org/abs/2210.03629", "2022-10-06"),
)
DEFAULT_PREFS = {"topics": ["Agent", "RAG", "评测"], "schedule": True, "time": "08:00"}
INTENT_TERMS = {
    "模型发布": ("model", "release", "模型发布"),
    "论文": ("paper", "research", "论文"),
    "工程": ("architecture", "tool", "工程"),
}
STOP = {"what", "the", "which", "with", "news", "latest", "today", "about", "and", "for", "ai", "how", "have"}
logger = logging.getLogger(__name__)


def terms(query: str) -> list[str]:
    lowered = query.lower()
    words = {word for word in re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", lowered) if len(word) > 1}
    expanded = []
    for name, aliases in {**TOPICS, **INTENT_TERMS}.items():
        if (name.lower() in words or (not name.isascii() and name.lower() in lowered)
                or any(alias in words if alias.isascii() else alias in lowered for alias in aliases)):
            expanded.extend((name, *aliases[:5]))
    chunks = chinese_terms(lowered)
    return list(dict.fromkeys([*sorted(words - STOP), *expanded, *chunks]))[:28]


class Store:
    def __init__(self, path: Path, *, read_only=False, vector_index: VectorIndex | None = None):
        self.path = path
        self.read_only = read_only
        self.vector_index = vector_index
        if read_only:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript(SCHEMA + VECTOR_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            self._migrate(db)
            records = []
            for name, category, title, summary, url, date in DEMO:
                records.append(make_article(Source("demo", name, "", category), title, summary, url, date))
            self._save_articles(db, records, demo=True)

    @contextmanager
    def connection(self):
        target = self.path.resolve().as_uri() + "?mode=ro" if self.read_only else self.path
        db = sqlite3.connect(target, timeout=10, uri=self.read_only)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def _migrate(self, db):
        columns = {row["name"] for row in db.execute("PRAGMA table_info(articles)")}
        if "revision" not in columns:
            db.execute("ALTER TABLE articles ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
        if "updated_at" not in columns:
            db.execute("ALTER TABLE articles ADD COLUMN updated_at TEXT")
        if self._read(db, "search_tokenizer") != "jieba-v1":
            db.execute("DELETE FROM article_search")
            for row in db.execute("SELECT id, title, summary, topics FROM articles"):
                self._index_article(db, row["id"], row["title"], row["summary"], json.loads(row["topics"]))
            self._set(db, "search_tokenizer", "jieba-v1")
        if db.execute("SELECT 1 FROM source_progress LIMIT 1").fetchone():
            return
        report = self._read(db, "refresh")
        if report:
            checked_at = datetime.fromisoformat(report["time"]).astimezone(SHANGHAI)
            for source in report["sources"]:
                self._save_source_progress(db, source, checked_at, scheduled=False)

    def _save_articles(self, db, records, demo=False):
        inserted, updated = set(), set()
        for article in records:
            article_id = ("demo-" if demo else "") + article["id"]
            existing = db.execute(
                """SELECT * FROM articles WHERE id=? OR (demo=? AND title_key=?)
                   ORDER BY id=? DESC LIMIT 1""",
                (article_id, demo, article["title_key"], article_id),
            ).fetchone()
            if existing:
                if self._update_article(db, existing, article) and article_id not in inserted:
                    updated.add(article_id)
                continue
            topics = json.dumps(article["topics"], ensure_ascii=False)
            result = db.execute(
                """INSERT INTO articles
                   (id, title_key, title, summary, url, published_at, source, category, topics, demo, revision, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(demo, title_key) DO NOTHING""",
                (article_id, article["title_key"], article["title"], article["summary"], article["url"],
                 article["published_at"], article["source"], article["category"], topics, demo,
                 article["revision"], article["updated_at"]),
            )
            if result.rowcount:
                self._index_article(db, article_id, article["title"], article["summary"], article["topics"])
                inserted.add(article_id)
        return len(inserted), len(updated)

    @staticmethod
    def _index_article(db, article_id, title, summary, topics):
        db.execute("INSERT INTO article_search VALUES (?, ?, ?, ?)",
                   (article_id, segmented(title), segmented(summary), segmented(" ".join(topics))))

    def _update_article(self, db, existing, article):
        preferred = prefer_content(existing, article)
        if existing["url"] != article["url"]:
            return False
        # A paper's publication date and stable ID survive revisions and source changes.
        dates = [date for date in (existing["published_at"], article["published_at"]) if date]
        published_at = min(dates, default=None)
        if not preferred:
            if published_at == existing["published_at"]:
                return False
            db.execute("UPDATE articles SET published_at=? WHERE id=?", (published_at, existing["id"]))
            return True

        title_key = article["title_key"]
        if title_key != existing["title_key"] and db.execute(
            "SELECT 1 FROM articles WHERE demo=? AND title_key=?", (existing["demo"], title_key)
        ).fetchone():
            # Keep the deduplication key when another article already owns the revised title.
            title_key = existing["title_key"]
        topics = json.dumps(article["topics"], ensure_ascii=False)
        payload = (title_key, article["title"], article["summary"], published_at, article["source"],
                   article["category"], topics, article["revision"], article["updated_at"])
        fields = ("title_key", "title", "summary", "published_at", "source", "category", "topics", "revision", "updated_at")
        if payload == tuple(existing[field] for field in fields):
            return False
        db.execute("""UPDATE articles SET title_key=?, title=?, summary=?, published_at=?, source=?, category=?,
                      topics=?, revision=?, updated_at=? WHERE id=?""", (*payload, existing["id"]))
        if any(article[field] != existing[field] for field in ("title", "summary")) or topics != existing["topics"]:
            db.execute("DELETE FROM article_search WHERE id=?", (existing["id"],))
            self._index_article(db, existing["id"], article["title"], article["summary"], article["topics"])
        return True

    @staticmethod
    def _set(db, key, value):
        db.execute("INSERT INTO kv VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, json.dumps(value, ensure_ascii=False)))

    @staticmethod
    def _read(db, key, default=None):
        row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def read(self, key, default=None):
        with self.connection() as db:
            return self._read(db, key, default)

    def preferences(self):
        return self.read("preferences", DEFAULT_PREFS)

    def save_preferences(self, value):
        with self.connection() as db:
            self._set(db, "preferences", value)

    def demo_mode(self):
        with self.connection() as db:
            return db.execute("SELECT 1 FROM articles WHERE demo=0 LIMIT 1").fetchone() is None

    def bookmark(self, article_id, saved):
        with self.connection() as db:
            if not db.execute("SELECT 1 FROM articles WHERE id=?", (article_id,)).fetchone():
                return False
            if saved:
                db.execute("INSERT OR IGNORE INTO bookmarks VALUES (?)", (article_id,))
            else:
                db.execute("DELETE FROM bookmarks WHERE article_id=?", (article_id,))
        return True

    @staticmethod
    def _log(db, kind, details):
        db.execute("INSERT INTO runs(kind, time, details) VALUES (?, ?, ?)",
                   (kind, datetime.now(SHANGHAI).isoformat(timespec="seconds"), json.dumps(details, ensure_ascii=False)))

    def log(self, kind, details):
        with self.connection() as db:
            self._log(db, kind, details)

    def runs(self):
        with self.connection() as db:
            rows = db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 25").fetchall()
        return [dict(row) | {"details": json.loads(row["details"])} for row in rows]

    @staticmethod
    def _save_source_progress(db, source, checked_at, *, scheduled):
        previous = db.execute("SELECT * FROM source_progress WHERE key=?", (source["key"],)).fetchone()
        day, attempts, last_success, retry_at = advance(previous, checked_at, success=source["state"] == "ok",
                                                        scheduled=scheduled)
        old_status = json.loads(previous["status"]) if previous else {}
        validators = {key: source.get(key, old_status.get(key)) for key in ("etag", "last_modified")}
        status = dict(source, **{key: value for key, value in validators.items() if key not in source},
                      last_checked_at=checked_at.isoformat(timespec="seconds"),
                      last_success_at=last_success, retry_at=retry_at)
        db.execute("""INSERT INTO source_progress VALUES (?, ?, ?, ?, ?, ?)
                      ON CONFLICT(key) DO UPDATE SET day=excluded.day, attempts=excluded.attempts,
                      last_success_at=excluded.last_success_at, retry_at=excluded.retry_at, status=excluded.status""",
                   (source["key"], day, attempts, last_success, retry_at, json.dumps(status, ensure_ascii=False)))
        return status

    def due_sources(self, now):
        with self.connection() as db:
            previous = {row["key"]: row for row in db.execute("SELECT * FROM source_progress")}
        return [source for source in SOURCES if is_due(previous.get(source.key), now.astimezone(SHANGHAI))]

    def validators(self):
        with self.connection() as db:
            snapshots = {row["key"]: json.loads(row["status"]) for row in db.execute("SELECT key, status FROM source_progress")}
        return {key: {name: status[name] for name in ("etag", "last_modified") if status.get(name)}
                for key, status in snapshots.items()}

    def refresh_report(self, results, elapsed, trigger, *, checked_at=None, trace=None):
        records = [row for _, rows in results for row in rows]
        now = (checked_at or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            added, updated = self._save_articles(db, records)
            sources = [self._save_source_progress(db, source, now, scheduled=trigger == "schedule")
                       for source, _ in results]
            status = {
                "time": now.isoformat(timespec="seconds"), "sources": sources, "added": added, "updated": updated,
                "successful": sum(source["state"] == "ok" for source in sources),
                "duration_ms": elapsed, "trigger": trigger, **(trace or {}),
            }
            self._set(db, "refresh", status)
            self._log(db, "refresh", status)
        return status

    def find(self, *, demo, query="", category="", days=0, saved=False, limit=30, offset=0,
             after="", before="", hybrid=True):
        where = [] if saved and demo is None else ["a.demo = ?"]
        args = [] if not where else [int(demo)]
        order = "COALESCE(a.updated_at, a.published_at) DESC"
        filters = []
        if category:
            filters.append(("a.category = ?", category))
        if after:
            filters.append(("a.published_at >= ?", after))
        if before:
            filters.append(("a.published_at < ?", before))
        if days and not demo:
            cutoff = datetime.now(timezone.utc) - timedelta(days=days)
            filters.append(("a.published_at >= ?", cutoff.isoformat(timespec="seconds")))
        for sql, value in filters:
            where.append(sql)
            args.append(value)
        if saved:
            where.append("b.article_id IS NOT NULL")
        select = """SELECT a.*, b.article_id IS NOT NULL AS saved FROM articles a
                    LEFT JOIN bookmarks b ON b.article_id=a.id"""
        scope = " AND ".join(where)
        keys = terms(query) if query.strip() else []
        if query.strip() and not keys:
            return []
        use_vectors = bool(keys and hybrid and self.vector_index and not self.read_only)
        page_limit = max(limit + offset, 40) if use_vectors else limit
        page_offset = 0 if use_vectors else offset
        if keys:
            lexical_query = " OR ".join(f'"{term}"' for term in keys)
            lexical_sql = f"""{select} JOIN article_search ON article_search.id=a.id
                WHERE {scope} AND article_search MATCH ?
                ORDER BY bm25(article_search, 0, 7, 1, 4), {order}, a.id LIMIT ? OFFSET ?"""
            lexical_args = (*args, lexical_query, page_limit, page_offset)
        else:
            lexical_sql = f"{select} WHERE {scope} ORDER BY {order}, a.id LIMIT ? OFFSET ?"
            lexical_args = (*args, page_limit, page_offset)
        with self.connection() as db:
            rows = list(db.execute(lexical_sql, lexical_args))
        if use_vectors:
            with self.connection() as db:
                candidates = list(db.execute(f"{select} WHERE {scope} ORDER BY {order}, a.id LIMIT ?",
                                             (*args, DENSE_CANDIDATES)))
                try:
                    dense = self.vector_index.rank(db, query, candidates, limit=page_limit)
                except (ImportError, OSError, RuntimeError, ValueError, sqlite3.Error):
                    db.rollback()
                    dense = []
                    logger.info("Dense retrieval unavailable; using BM25")
            rows = reciprocal_rank(rows, dense)[offset:offset + limit]
        return [dict(row) | {"topics": json.loads(row["topics"]), "saved": bool(row["saved"]),
                             "demo": bool(row["demo"])} for row in rows]

    def digest(self, demo):
        today = datetime.now(SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0)
        articles = self.find(demo=demo, after="" if demo else today.astimezone(timezone.utc).isoformat(), limit=120)
        period = "历史样例" if demo else "今日"
        if not demo and not articles:
            articles = self.find(demo=False, days=7, limit=120)
            period = "近 7 天"
        selected = set(self.preferences()["topics"])
        highlights = sorted(articles, key=lambda article: len(selected.intersection(article["topics"])), reverse=True)[:3]
        return {"date": today.date().isoformat(), "period": period, "count": len(articles), "highlights": highlights}

    def state(self):
        demo = self.demo_mode()
        with self.connection() as db:
            report = self._read(db, "refresh")
            states = {row["key"]: json.loads(row["status"]) for row in db.execute("SELECT key, status FROM source_progress")}
        return {
            "demo": demo, "digest": self.digest(demo), "preferences": self.preferences(), "refresh": report,
            "sources": [
                states.get(source.key, {"key": source.key, "name": source.name, "url": source.url,
                                        "state": "pending", "count": 0, "detail": ""})
                for source in SOURCES
            ],
        }


def prefer_content(existing, candidate):
    """Newer explicit paper versions win, even when feeds list an older version later."""
    if existing["url"] != candidate["url"]:
        # A title conflict alone does not establish that two URLs name the same paper.
        return False
    if candidate["revision"] != existing["revision"]:
        return candidate["revision"] > existing["revision"]
    if candidate["source"] != existing["source"]:
        return candidate["source"] == ARXIV_SOURCE.name
    if existing["updated_at"]:
        return bool(candidate["updated_at"] and candidate["updated_at"] >= existing["updated_at"])
    return True
