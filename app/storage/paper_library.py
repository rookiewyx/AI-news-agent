"""Local paper browsing and coverage metrics. Never changes the agent retrieval policy."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
import re
import sqlite3
from time import perf_counter

from app.ingestion.catalog import ARXIV_FEEDS, DEFAULT_SUBSCRIPTIONS, SHANGHAI
from app.storage import papers
from app.storage.store import ARTICLE_FIELDS, ARTICLE_TABLES, Store, terms


def quality(store: Store):
    today = datetime.now(SHANGHAI).date().isoformat()
    with store.connection() as db:
        db.execute("BEGIN")
        summary = dict(db.execute("""
            SELECT count(*) AS total, count(a.published_at) AS dated,
                   count(*) - count(a.published_at) AS missing_dates,
                   count(*) FILTER (WHERE a.published_at IS NULL AND m.arxiv_id <> '') AS backfillable,
                   count(*) FILTER (WHERE m.authors <> '[]') AS with_authors,
                   count(*) FILTER (WHERE m.doi <> '') AS with_doi,
                   count(*) FILTER (WHERE substr(m.first_seen_at,1,10)=?) AS today_added,
                   count(d.article_id) AS with_fulltext, max(m.first_seen_at) AS latest_seen_at
            FROM paper_metadata m JOIN articles a ON a.id=m.article_id
            LEFT JOIN paper_documents d ON d.article_id=a.id AND d.revision=a.revision
            WHERE a.demo=0 AND a.category='papers'""", (today,)).fetchone())
        sources = db.execute("""
            WITH coverage AS (
                SELECT article_id, count(*) AS n FROM paper_sources GROUP BY article_id
            )
            SELECT s.source AS name, count(*) AS count, count(*) FILTER (WHERE n=1) AS sole
            FROM paper_sources s JOIN coverage USING(article_id)
            GROUP BY s.source ORDER BY count DESC, name""")
        summary["sources"] = [dict(name=r["name"], count=r["count"], unique=r["sole"]) for r in sources]
        summary["overlap"] = summary["total"] - sum(s["unique"] for s in summary["sources"])
        return dict(summary, subscriptions=store._read(db, "paper_subscriptions", DEFAULT_SUBSCRIPTIONS),
                    categories=list(ARXIV_FEEDS), last_import=store._read(db, "paper_last_import"),
                    parse=store._read(db, "paper_parse", {"attempts": 0, "successes": 0}))


def record_parse(store, success):
    try:
        with store.connection() as db:
            db.execute("PRAGMA busy_timeout=250")
            db.execute("BEGIN IMMEDIATE")
            counts = store._read(db, "paper_parse", {"attempts": 0, "successes": 0})
            counts["attempts"] += 1
            counts["successes"] += int(success)
            store._set(db, "paper_parse", counts)
    except sqlite3.OperationalError:
        # A contended counter should never hide the result of an explicit download.
        return


class Ranking:
    """Preference and paper metadata break ties behind direct query matches."""
    def __init__(self, query, interests):
        self.query = query.strip().casefold()
        self.words = set(re.findall(r"[\w]+", self.query)) - {"a", "the", "of", "in", "for", "and"}
        self.interests = set(interests)
        now = datetime.now(timezone.utc)
        self.now = now.isoformat(timespec="seconds")
        self.cutoff = (now - timedelta(days=30)).isoformat(timespec="seconds")

    def signals(self, title, summary, topics, published, updated, venue, review, citations, code,
                authors, article_id, arxiv_id, doi, openalex_id, openreview_id):
        title, summary = title.casefold(), summary.casefold()
        if self.query and self.query in (article_id, arxiv_id, doi, openalex_id.lower(), openreview_id.lower()):
            yield 110, "论文编号匹配"
        elif self.query and self.query in title:
            yield 80, "标题包含检索词"
        elif self.query and self.query in authors.casefold():
            yield 55, "作者匹配检索词"
        elif self.query and self.query in venue.casefold():
            yield 50, "发表平台匹配检索词"
        elif self.query and self.query in summary:
            yield 50, "摘要包含检索词"
        elif self.words:
            hits = sum(word in title or word in summary for word in self.words)
            if hits:
                yield round(36 * hits / len(self.words)), f"标题或摘要匹配 {hits}/{len(self.words)} 个关键词"
            else:
                yield 0, "标题和摘要未直接匹配检索词"
        shared = self.interests.intersection(topics)
        if shared:
            yield min(12, len(shared) * 6), "关注方向 " + "、".join(sorted(shared))
        if published and self.cutoff <= published <= self.now:
            yield 5, "近 30 天发布"
        elif updated and self.cutoff <= updated <= self.now:
            yield 2, "近 30 天修订"
        if code:
            yield 3, "提供代码链接"
        if review == "accepted":
            yield 2, "有公开录用记录"
        elif venue and not review:
            yield 1, "有会议或期刊信息"
        if citations:
            yield min(3, 1 + int(math.log10(citations))), f"被引 {citations} 次"

    def score(self, title, summary, topics, *rest):
        return sum(weight for weight, _ in self.signals(title, summary, json.loads(topics), *rest))

    def explain(self, article, academic):
        return [reason for _, reason in self.signals(
            article["title"], article["summary"], article["topics"], article["published_at"],
            article["updated_at"], academic["venue"], academic["review_status"],
            academic["citation_count"], academic["code_url"], json.dumps(academic["authors"], ensure_ascii=False),
            article["id"], academic["arxiv_id"], academic["doi"], academic["openalex_id"], academic["openreview_id"])]


def _page(db, ranking, *, limit, offset=0, recent=False, ids=None):
    """Rank across the complete filtered set before applying a stable page boundary."""
    filters = ["a.demo=0", "a.category='papers'"]
    args = []
    if ids is not None:
        if not ids:
            return []
        filters.append("a.id IN (" + ",".join("?" for _ in ids) + ")")
        args.extend(ids)
    elif re.fullmatch(r"[a-f0-9]{24}", ranking.query):
        filters.append("a.id=?")
        args.append(ranking.query)
    elif re.fullmatch(r"\d{4}\.\d{4,5}|10\.\d{4,9}/\S+|w\d+", ranking.query):
        filters.append("(m.arxiv_id=? OR m.doi=? OR m.openalex_id=?)")
        args.extend([ranking.query, ranking.query, ranking.query.upper()])
    elif ranking.query:
        keys = terms(ranking.query)
        match = " OR ".join('"' + key.replace('"', '""') + '"' for key in keys)
        lookup = """instr(lower(a.title),?) OR instr(lower(m.authors),?) OR instr(lower(m.venue),?)
                    OR lower(m.openreview_id)=?"""
        args.extend([ranking.query] * 4)
        if match:
            lookup += " OR a.id IN (SELECT id FROM article_search WHERE article_search MATCH ?)"
            args.append(match)
        filters.append("(" + lookup + ")")

    db.create_function("paper_score", 15, ranking.score, deterministic=True)
    order = "coalesce(a.updated_at,a.published_at) DESC, a.id"
    if not recent:
        order = "score DESC, " + order
    rows = db.execute(f"""
        SELECT {ARTICLE_FIELDS}, d.format, d.chunks,
               paper_score(a.title,a.summary,a.topics,a.published_at,a.updated_at,
                           m.venue,m.review_status,m.citation_count,m.code_url,
                           m.authors,a.id,m.arxiv_id,m.doi,m.openalex_id,m.openreview_id) AS score
        FROM {ARTICLE_TABLES} JOIN paper_metadata m ON m.article_id=a.id
        LEFT JOIN paper_documents d ON d.article_id=a.id AND d.revision=a.revision
        WHERE {' AND '.join(filters)} ORDER BY {order} LIMIT ? OFFSET ?""", (*args, limit, offset)).fetchall()
    details = papers.metadata(db, [row["id"] for row in rows])
    items = []
    for row in rows:
        item = dict(row, saved=bool(row["saved"]), demo=False, topics=json.loads(row["topics"]))
        fmt, chunks = item.pop("format"), item.pop("chunks")
        if fmt:
            item["paper"] = {"format": fmt, "chunks": chunks}
        info = details[row["id"]]
        info["links"] = info["sources"]
        info["sources"] = [src["source"] for src in info["links"]]
        item.update(academic=info, reasons=ranking.explain(item, info))
        items.append(item)
    return items


def browse(store, query, sort, offset, limit):
    ranking = Ranking(query, store.preferences()["topics"])
    with store.connection() as db:
        db.execute("BEGIN")
        items = _page(db, ranking, offset=offset, limit=limit+1, recent=sort == "recent")
        return {"items": items[:limit], "has_more": len(items) > limit}


def missing_ids(store, limit=20):
    # Rotate across missing IDs. A withdrawn or unavailable record must not starve the next batch.
    with store.connection() as db:
        cursor = store._read(db, "paper_backfill_cursor", "")
        return [row[0] for row in db.execute("""
            SELECT m.arxiv_id FROM paper_metadata m JOIN articles a ON m.article_id=a.id
            WHERE m.arxiv_id<>'' AND a.published_at IS NULL AND a.demo=0
            ORDER BY m.arxiv_id<=?,m.arxiv_id LIMIT ?""", (cursor, limit))]


def _fill_dates(db, records, requested, matched):
    # A date repair must not adopt a new revision, invalidate full text or insert unexpected IDs.
    for record in records:
        paper_id = papers.describe(record)["arxiv_id"]
        if paper_id not in requested or not record.get("published_at"):
            continue
        row = db.execute("SELECT article_id FROM paper_metadata WHERE arxiv_id<>'' AND arxiv_id=?",
                         (paper_id,)).fetchone()
        if row and db.execute("""UPDATE articles SET published_at=?
                WHERE id=? AND published_at IS NULL AND demo=0 AND category='papers'""",
                (record["published_at"], row[0])).rowcount:
            db.execute("UPDATE paper_metadata SET year=? WHERE article_id=? AND year IS NULL",
                       (int(record["published_at"][:4]), row[0]))
            matched.append(row[0])
    Store._set(db, "paper_backfill_cursor", requested[-1])


def commit_search(store, results, query, start, *, requested=None):
    """One transaction per user operation. Do not change RSS schedules, validators or prompt history."""
    sources = [status for status, _ in results]
    records = [item for status, rows in results if status["state"] == "ok" for item in rows]
    ranking = Ranking(query, store.preferences()["topics"])
    matched = []
    stamp = datetime.now(SHANGHAI).isoformat(timespec="seconds")
    with store.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        if requested is not None:
            if requested and any(s["state"] == "ok" for s in sources):
                _fill_dates(db, records, requested, matched)
            added, updated = 0, len(matched)
        else:
            added, updated = store._save_articles(db, records, matched=matched, seen_at=stamp)
        unique = list(dict.fromkeys(matched))
        elapsed = round((perf_counter() - start) * 1000)
        report = dict(added=added, updated=updated, matched=len(unique), sources=sources,
                      duration_ms=elapsed, has_more=any(s.get("has_more") for s in sources))
        if requested is not None:
            report.update(filled=updated, requested=len(requested))
        elif records:
            stats = store._record_paper_import(db, len(records), matched, elapsed, stamp)
            report.update(duplicates=stats["duplicates"], skipped=stats["skipped"])
        items = _page(db, ranking, limit=len(unique), ids=unique)
    return dict(report, items=items)
