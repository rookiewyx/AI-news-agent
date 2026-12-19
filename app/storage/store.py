"""SQLite persistence, full-text retrieval, and digest ranking."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import logging
import re
import sqlite3

from app.ingestion import paper_text
from app.ingestion.catalog import (
    ARXIV_SOURCE, DEFAULT_SUBSCRIPTIONS, SHANGHAI, TOPICS, Source, make_article, subscribed_sources,
)
from app.ingestion.collection_schedule import advance, is_due
from app.retrieval import passages as paragraphs
from app.retrieval.retrieval import chinese_terms, reciprocal_rank, segmented
from app.retrieval.vector_index import ENCODING, MAX_COSINE_DISTANCE, SCHEMA as VECTOR_SCHEMA, VectorIndex, fingerprint
from app.storage import papers

SCHEMA = """
PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS articles (
    id TEXT PRIMARY KEY, title_key TEXT NOT NULL, title TEXT NOT NULL, summary TEXT NOT NULL,
    url TEXT NOT NULL, published_at TEXT, source TEXT NOT NULL, category TEXT NOT NULL,
    topics TEXT NOT NULL, demo INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT, UNIQUE(demo, title_key)
);
CREATE INDEX IF NOT EXISTS articles_date ON articles(demo, published_at DESC);
CREATE INDEX IF NOT EXISTS model_dates ON articles(source, published_at) WHERE demo=0 AND category='models';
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
     "https://arxiv.org/abs/2501.12948v1", "2025-01-22"),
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
# These terms describe the search scope. "This paper ..." is not evidence for an
# unrelated technical question that happens to include the word 论文.
PAPER_STOP = frozenset({"论文", "研究论文", "paper", "papers", "research", "this", "that", "are", "does",
                        "from", "where", "when", "you", "can", "of", "in", "is", "it", "to", "on", "an"})
ARTICLE_FIELDS = "a.*, b.article_id IS NOT NULL AS saved"
ARTICLE_TABLES = "articles a LEFT JOIN bookmarks b ON b.article_id=a.id"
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


def model_match(query: str) -> str:
    """Preserve model identifiers. Never expand an exact brand to the open-model topic."""
    query = query.casefold().replace("深度求索", "deepseek").replace("anthropic", "claude")
    parts = re.findall(r"[a-z0-9]+(?:[.-][a-z0-9]+)*|[\u3400-\u9fff]+", query)
    return " AND ".join(f'"{segmented(part).strip()}"' for part in dict.fromkeys(parts))


class Store:
    def __init__(self, path: Path, *, read_only=False, vector_index: VectorIndex | None = None,
                 reranker=None):
        self.path = path
        self.read_only = read_only
        self.vector_index = vector_index
        self.reranker = reranker
        if read_only:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript(SCHEMA + VECTOR_SCHEMA + paper_text.SCHEMA + paragraphs.SCHEMA + papers.SCHEMA)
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
        papers.migrate(db)
        if self._read(db, "vector_encoding") != ENCODING:
            # Preserve compatible vectors from older databases. Future text edits
            # invalidate their own vector in the same transaction as the FTS update.
            db.create_function("expected_vector", 2, fingerprint)
            db.execute("""DELETE FROM article_vectors WHERE NOT EXISTS (
                            SELECT 1 FROM articles a WHERE a.id=article_id
                            AND expected_vector(a.title, a.summary)=fingerprint)""")
            self._set(db, "vector_encoding", ENCODING)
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

    def _save_articles(self, db, records, demo=False, *, matched=None, seen_at=None):
        inserted, updated = set(), set()
        seen_at = seen_at or datetime.now(SHANGHAI).isoformat()
        for article in records:
            article_id = ("demo-" if demo else "") + article["id"]
            title_key = article["title_key"]
            if not demo and article["category"] == "papers":
                info = papers.describe(article)
                existing, safe = papers.resolve(db, article, info)
                if not safe:
                    continue
                # Keep the legacy unique constraint without discarding distinct
                # publications that happen to have the same normalized title.
                if not existing and db.execute(
                    "SELECT 1 FROM articles WHERE demo=0 AND title_key=?", (title_key,)
                ).fetchone():
                    title_key += "#" + article_id
            else:
                info = None
                existing = db.execute(
                    """SELECT * FROM articles WHERE id=? OR (demo=? AND title_key=?)
                       ORDER BY id=? DESC LIMIT 1""",
                    (article_id, demo, title_key, article_id),
                ).fetchone()
            if existing:
                article_id = existing["id"]
                changed = self._update_article(db, existing, article)
            else:
                topics = json.dumps(article["topics"], ensure_ascii=False)
                db.execute(
                    """INSERT INTO articles
                       (id, title_key, title, summary, url, published_at, source, category, topics, demo, revision, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (article_id, title_key, article["title"], article["summary"], article["url"],
                     article["published_at"], article["source"], article["category"], topics, demo,
                     article["revision"], article["updated_at"]),
                )
                self._index_article(db, article_id, article["title"], article["summary"], article["topics"])
                inserted.add(article_id)
                changed = False
            if info is not None:
                changed |= papers.record(db, article_id, article, info, seen_at)
                if matched is not None:
                    matched.append(article_id)
            if changed and article_id not in inserted:
                updated.add(article_id)
        return len(inserted), len(updated)

    @staticmethod
    def _index_article(db, article_id, title, summary, topics):
        db.execute("INSERT INTO article_search VALUES (?, ?, ?, ?)",
                   (article_id, segmented(title), segmented(summary), segmented(" ".join(topics))))

    def _update_article(self, db, existing, article):
        preferred = prefer_content(existing, article)
        if (existing["url"] != article["url"]
                and (existing["category"] != "papers" or article["category"] != "papers")):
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
        payload = (title_key, article["title"], article["summary"], published_at, article["url"], article["source"],
                   article["category"], topics, article["revision"], article["updated_at"])
        fields = ("title_key", "title", "summary", "published_at", "url", "source", "category", "topics", "revision", "updated_at")
        if payload == tuple(existing[field] for field in fields):
            return False
        db.execute("""UPDATE articles SET title_key=?, title=?, summary=?, published_at=?, url=?, source=?, category=?,
                      topics=?, revision=?, updated_at=? WHERE id=?""", (*payload, existing["id"]))
        text_changed = any(article[field] != existing[field] for field in ("title", "summary"))
        if text_changed or any(existing[key] != article[key] for key in ("url", "revision", "updated_at")):
            paper_text.invalidate(db, existing["id"])
        if text_changed:
            db.execute("DELETE FROM article_vectors WHERE article_id=?", (existing["id"],))
        if text_changed or topics != existing["topics"]:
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

    def sources(self):
        return subscribed_sources(self.read("paper_subscriptions", DEFAULT_SUBSCRIPTIONS))

    def due_sources(self, now):
        with self.connection() as db:
            previous = {row["key"]: row for row in db.execute("SELECT * FROM source_progress")}
        return [source for source in self.sources() if is_due(previous.get(source.key), now.astimezone(SHANGHAI))]

    def validators(self):
        with self.connection() as db:
            snapshots = {row["key"]: json.loads(row["status"]) for row in db.execute("SELECT key, status FROM source_progress")}
        return {key: {name: status[name] for name in ("etag", "last_modified") if status.get(name)}
                for key, status in snapshots.items()}

    @staticmethod
    def _record_paper_import(db, raw, matched, elapsed, at):
        """A duplicate is a repeated ID in this batch, never a conflicting identity or a replay."""
        count = len(set(matched))
        summary = dict(raw=raw, matched=count, duplicates=len(matched) - count,
                       skipped=raw - len(matched), duration_ms=elapsed, at=at)
        Store._set(db, "paper_last_import", summary)
        return summary

    def refresh_report(self, results, elapsed, trigger, *, checked_at=None, trace=None):
        records = [row for _, rows in results for row in rows]
        now = (checked_at or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            matched = []
            added, updated = self._save_articles(db, records, matched=matched, seen_at=now.isoformat(timespec="seconds"))
            paper_count = sum(record["category"] == "papers" for record in records)
            if paper_count:
                self._record_paper_import(db, paper_count, matched, elapsed, now.isoformat(timespec="seconds"))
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

    def prepare_index(self, *, on_progress=None, stop=None):
        """Explicit warmup for the application worker and offline evaluators."""
        if self.vector_index is None or self.read_only:
            raise RuntimeError("Dense indexing is disabled")
        with self.connection() as db:
            progress = self.vector_index.fill(db, on_progress=on_progress, stop=stop)
            if db.execute("SELECT 1 FROM paper_passages LIMIT 1").fetchone():
                from app.retrieval.vector_index import load_extension
                paragraphs.fill(db, self.vector_index, load_extension(db), stop)
            return progress

    def _dense_rows(self, db, scope, args, query_blob, limit, stats):
        """Score the complete filtered set, never a partially populated cache."""
        try:
            total, indexed = db.execute(
                f"""SELECT count(*), count(v.article_id) FROM {ARTICLE_TABLES}
                    LEFT JOIN article_vectors v ON v.article_id=a.id WHERE {scope}""", args,
            ).fetchone()
            if not total:
                return []
            if indexed != total:
                stats["fallback"] = "index_warming"
                return []
            blob = query_blob()
            matches = db.execute(
                f"""SELECT {ARTICLE_FIELDS}, vec_distance_cosine(v.embedding, ?) AS distance
                    FROM {ARTICLE_TABLES} JOIN article_vectors v ON v.article_id=a.id
                    WHERE {scope} AND distance <= ?
                    ORDER BY distance, a.id LIMIT ?""",
                (blob, *args, MAX_COSINE_DISTANCE, limit),
            ).fetchall()
        except (ImportError, OSError, RuntimeError, ValueError, sqlite3.Error):
            stats["fallback"] = "dense_unavailable"
            logger.info("Dense retrieval unavailable; using BM25")
            return []
        if matches:
            stats.update(dense_hits=len(matches), best_dense_distance=matches[0]["distance"])
        return matches

    def find(self, *, demo, query="", category="", days=0, saved=False, limit=30, offset=0,
             after="", before="", hybrid=True, dense_query=None, dense_only_max_distance=None,
             diagnostics=None, include_updates=False, rerank=True, model_browser=False):
        stats = diagnostics if diagnostics is not None else {}
        stats.update(lexical_hits=0, dense_hits=0, fallback="", dense_rejected=False, best_dense_distance=None)
        for key in ("page_distances", "cross_scores", "passage_fallback"):
            stats.pop(key, None)
        where = [] if saved and demo is None else ["a.demo = ?"]
        args = [] if not where else [int(demo)]
        latest = "COALESCE(a.updated_at, a.published_at)"
        order = "a.published_at DESC" if model_browser and category == "models" else f"{latest} DESC"
        date_field = latest if include_updates else "a.published_at"
        filters = []
        if category:
            filters.append(("a.category = ?", category))
        if model_browser and category == "models" and query.strip():
            match = model_match(query)
            if not match:
                return []
            # Local library browsing is chronological. Keep semantic expansion,
            # passage fusion and reranking on the independent Agent path.
            filters.append(("a.id IN (SELECT id FROM article_search WHERE article_search MATCH ?)", match))
            query = ""
        if after:
            filters.append((f"{date_field} >= ?", after))
        if before:
            filters.append((f"{date_field} < ?", before))
        if days and not demo:
            cutoff = datetime.now(timezone.utc) - timedelta(days=days)
            filters.append((f"{date_field} >= ?", cutoff.isoformat(timespec="seconds")))
        for sql, value in filters:
            where.append(sql)
            args.append(value)
        if saved:
            where.append("b.article_id IS NOT NULL")
        select = f"SELECT {ARTICLE_FIELDS} FROM {ARTICLE_TABLES}"
        scope = " AND ".join(where)
        keys = terms(query) if query.strip() else []
        if query.strip() and not keys:
            return []
        use_vectors = bool(keys and hybrid and self.vector_index)
        if keys and hybrid and not use_vectors:
            stats["fallback"] = "dense_disabled"
        # For queries, fuse and rerank the candidate window before slicing the page.
        page_limit = max(limit + offset, 40) if keys else limit
        page_offset = 0 if keys else offset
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
            # Every candidate and passage belongs to the same SQLite snapshot.
            db.execute("BEGIN")
            lexical = list(db.execute(lexical_sql, lexical_args))
            dense, papers, passages = [], [], {}
            if keys:
                stats["lexical_hits"] = len(lexical)
                text_keys = terms(dense_query) if dense_query and dense_query != query else keys
                passage_query = " OR ".join(f'"{term}"' for term in text_keys if term.lower() not in PAPER_STOP)
                blob = None

                def query_blob():
                    nonlocal blob
                    if blob is None:
                        blob = self.vector_index.query_blob(db, dense_query or query)
                    return blob

                if use_vectors:
                    words, vectors = paragraphs.candidates(
                        db, passage_query, scope, args, query_blob=query_blob, limit=page_limit, stats=stats)
                    dense = self._dense_rows(db, scope, args, query_blob, page_limit, stats)
                else:
                    words, vectors = [], []
                    # Preserve lexical-only diversity even with many hits from a single article.
                    passages = {p["article_id"]: p for p in paper_text.search_passages(
                        db, passage_query, scope=scope, args=args, limit=page_limit)}
            else:
                words, vectors = [], []
            ids = set(passages) | {item["passage"]["article_id"] for item in [*words, *vectors]}
            by_id = {}
            if ids:
                markers = ",".join("?" for _ in ids)
                by_id = {r["id"]: r for r in db.execute(
                    f"{select} WHERE {scope} AND a.id IN ({markers})", (*args, *ids))}
            ready = {r["id"] for r in [*lexical, *dense, *by_id.values()] if r["category"] == "papers"}
            info = {}
            if ready:
                markers = ",".join("?" for _ in ready)
                info = {r["article_id"]: {"format": r["format"], "chunks": r["chunks"]} for r in db.execute(
                    f"SELECT article_id,format,chunks FROM paper_documents WHERE article_id IN ({markers})", tuple(ready))}

        # Rerank citable parents before collapsing to one passage per article. No open SQLite snapshot.
        distances = {r["id"]: r["distance"] for r in dense}
        if keys:
            ceiling = dense_only_max_distance if dense_only_max_distance is not None else MAX_COSINE_DISTANCE
            vectors = [v for v in vectors if v["distance"] <= ceiling]
            ranked = paragraphs.rank(dense_query or query, words, vectors,
                                     self.reranker if rerank and vectors else None, page_limit)
            for match in ranked:
                passage = match["passage"]
                key = passage["article_id"]
                if key not in passages:
                    passages[key] = passage
                    if "distance" in match:
                        distances[key] = min(distances.get(key, 2), match["distance"])
            papers = [by_id[key] for key in passages]
            stats["passage_hits"] = len(papers)
            if not lexical and not papers and dense and stats["best_dense_distance"] > ceiling:
                stats["dense_rejected"] = True
                dense = []
        rows = reciprocal_rank(lexical, papers, dense) if keys else lexical
        result = []
        for row in rows:
            record = dict(row)
            record.pop("distance", None)
            record.update(topics=json.loads(row["topics"]), saved=bool(row["saved"]), demo=bool(row["demo"]))
            if record["id"] in passages:
                record["passage"] = passages[record["id"]]
            if record["id"] in info:
                record["paper"] = info[record["id"]]
            result.append(record)

        if keys and rerank and self.reranker and result:
            # Never hold SQLite locks during a cross-encoder call.
            result[:20] = self.reranker.rerank(dense_query or query, result[:20], lexical=lexical,
                                               dense=dense, diagnostics=stats)
        page = result[offset:offset + limit] if keys else result
        if diagnostics is not None and distances:
            stats["page_distances"] = [distances.get(row["id"]) for row in page]
        if "cross_scores" in stats:
            stats["cross_scores"] = stats["cross_scores"][offset:offset + limit]
        return page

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
            counts = {row["source"]: row for row in db.execute(
                """SELECT source, count(*) AS n, max(published_at) AS latest FROM articles
                   WHERE demo=0 AND category='models' GROUP BY source""")}
        sources = []
        for source in self.sources():
            entry = states.get(source.key, {"key": source.key, "name": source.name, "url": source.url,
                                            "state": "pending", "count": 0, "detail": ""})
            if source.category == "models":
                stats = counts.get(source.name)
                entry.update(model_count=stats["n"] if stats else 0, latest_model_at=stats["latest"] if stats else None,
                             registry=source.parser == "registry")
            sources.append(entry)
        return {
            "demo": demo, "digest": self.digest(demo), "preferences": self.preferences(), "refresh": report,
            "sources": sources,
        }


def prefer_content(existing, candidate):
    """Newer explicit paper versions win, even when feeds list an older version later."""
    both_papers = existing["category"] == candidate["category"] == "papers"
    if existing["url"] != candidate["url"]:
        # Identity was established by papers.resolve. Prefer a full-text capable
        # landing page, but keep the ID referenced by bookmarks and snapshots.
        if not both_papers or existing["url"].startswith("https://arxiv.org/abs/"):
            return False
        return (candidate["url"].startswith("https://arxiv.org/abs/")
                or (not existing["summary"] and bool(candidate["summary"])))
    if candidate["revision"] != existing["revision"]:
        return candidate["revision"] > existing["revision"]
    if both_papers and bool(existing["summary"]) != bool(candidate["summary"]):
        return bool(candidate["summary"])
    if candidate["source"] != existing["source"]:
        if both_papers:
            # Prefer the explicit Atom version over an RSS announcement. Two
            # subscriptions for the same version must not swap owners on every refresh.
            def priority(source):
                return 2 if source == "arXiv API" else int(source.startswith("arXiv"))
            return priority(candidate["source"]) > priority(existing["source"])
        return candidate["source"] == ARXIV_SOURCE.name
    if existing["updated_at"]:
        return bool(candidate["updated_at"] and candidate["updated_at"] >= existing["updated_at"])
    return True
