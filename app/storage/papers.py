"""Stable paper identities and provenance. All writes share the article transaction."""
from __future__ import annotations

import json
import re
from unicodedata import normalize
from urllib.parse import parse_qs, unquote, urlsplit


IDENTIFIERS = ("arxiv_id", "doi", "openreview_id", "openalex_id")
FIELDS = (*IDENTIFIERS, "authors", "venue", "year", "citation_count", "code_url", "categories", "review_status")
SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_metadata (
    article_id TEXT PRIMARY KEY REFERENCES articles(id) ON DELETE CASCADE,
    arxiv_id TEXT NOT NULL, doi TEXT NOT NULL, openreview_id TEXT NOT NULL, openalex_id TEXT NOT NULL,
    authors TEXT NOT NULL, venue TEXT NOT NULL, year INTEGER, citation_count INTEGER,
    code_url TEXT NOT NULL, categories TEXT NOT NULL, review_status TEXT NOT NULL,
    title_match TEXT NOT NULL, first_seen_at TEXT
);
CREATE INDEX IF NOT EXISTS paper_title ON paper_metadata(title_match);
CREATE TABLE IF NOT EXISTS paper_sources (
    article_id TEXT NOT NULL REFERENCES paper_metadata(article_id) ON DELETE CASCADE,
    source TEXT NOT NULL, url TEXT NOT NULL, first_seen_at TEXT, last_seen_at TEXT,
    PRIMARY KEY(article_id, source)
);
CREATE TABLE IF NOT EXISTS paper_references (
    article_id TEXT NOT NULL REFERENCES paper_metadata(article_id) ON DELETE CASCADE,
    openalex_id TEXT NOT NULL,
    PRIMARY KEY(article_id, openalex_id)
);
""" + "".join(f"CREATE UNIQUE INDEX IF NOT EXISTS paper_{key} ON paper_metadata({key}) WHERE {key} <> '';"
              for key in IDENTIFIERS)


def _text(value, limit=200):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _names(value):
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(name for item in value[:100] if (name := _text(item))))


def _url(value):
    if not isinstance(value, str) or len(value) > 2048:
        return ""
    try:
        url = urlsplit(value)
        if url.scheme == "https" and url.hostname and url.username is None:
            return value
    except ValueError:
        pass
    return ""


def _match_title(title):
    return re.sub(r"[^\w+#]", "", normalize("NFKC", title).casefold())


def _openalex_id(value):
    if not isinstance(value, str):
        return ""
    match = re.fullmatch(r"(?:https://openalex\.org/)?(W[0-9]{1,24})", value)
    return match[1] if match else ""


def describe(article):
    """Accept provider metadata and infer missing IDs from legacy landing URLs."""
    raw = article.get("paper") or {}
    url = urlsplit(article["url"])
    arxiv = _text(raw.get("arxiv_id"))
    doi = _text(raw.get("doi"), 500).lower()
    review = _text(raw.get("openreview_id"))
    alex = _text(raw.get("openalex_id"))
    if url.hostname == "arxiv.org" and url.path.startswith("/abs/"):
        arxiv = url.path[5:]
    elif url.hostname == "openreview.net":
        review = parse_qs(url.query).get("id", [review])[0]
    elif url.hostname == "openalex.org":
        alex = url.path.strip("/")
    elif url.hostname in ("doi.org", "dx.doi.org"):
        doi = unquote(url.path[1:]).lower()

    doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", doi)
    if not re.fullmatch(r"10\.\d{4,9}/\S+", doi):
        doi = ""
    if doi.startswith("10.48550/arxiv."):
        arxiv = arxiv or doi.split("/", 1)[1][6:]
    arxiv = re.sub(r"v\d+$", "", arxiv)
    year, count = raw.get("year"), raw.get("citation_count")
    if type(year) is not int and re.match(r"\d{4}-", article.get("published_at") or ""):
        year = int(article["published_at"][:4])
    return {
        "arxiv_id": arxiv if re.fullmatch(r"\d{4}\.\d{4,5}", arxiv) else "",
        "doi": doi,
        "openalex_id": _openalex_id(alex),
        "openreview_id": review if re.fullmatch(r"[\w-]{1,128}", review) else "",
        "authors": _names(raw.get("authors")), "categories": sorted(_names(raw.get("categories"))),
        "venue": _text(raw.get("venue")), "review_status": _text(raw.get("review_status")),
        "year": year if type(year) is int and 1000 <= year <= 9999 else None,
        "citation_count": count if type(count) is int and 0 <= count < 2**63 else None,
        "code_url": _url(raw.get("code_url")),
    }


def _decode(row):
    result = dict(row)
    result.pop("article_id")
    result.pop("title_match")
    for key in ("authors", "categories"):
        result[key] = json.loads(result[key])
    return result


def metadata(db, ids) -> dict[str, dict]:
    """Batch fetch display fields for real papers, including on pre-migration readers."""
    ids = list(dict.fromkeys(ids))
    tables = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE name IN ('paper_metadata','paper_references')"
    )}
    if not ids or "paper_metadata" not in tables:
        return {}
    result = {}
    for start in range(0, len(ids), 500):
        batch = ids[start:start + 500]
        slots = ",".join("?" for _ in batch)
        where = f"WHERE article_id IN ({slots})"
        for row in db.execute("SELECT * FROM paper_metadata " + where, batch):
            result[row["article_id"]] = dict(_decode(row), sources=[], related=[])
        for row in db.execute("SELECT article_id,source,url FROM paper_sources " + where + " ORDER BY source", batch):
            result[row["article_id"]]["sources"].append({"source": row["source"], "url": row["url"]})
        if "paper_references" not in tables:
            continue
        # Resolve IDs on read, including works imported after the citing paper.
        rows = db.execute(f"""
            SELECT * FROM (
                SELECT r.article_id, a.id, a.title, a.url,
                       row_number() OVER (PARTITION BY r.article_id ORDER BY r.openalex_id) AS position
                FROM paper_references r
                JOIN paper_metadata m ON m.openalex_id=r.openalex_id AND m.openalex_id<>''
                JOIN articles a ON a.id=m.article_id
                JOIN articles origin ON origin.id=r.article_id
                WHERE r.article_id IN ({slots}) AND a.id<>r.article_id
                  AND a.demo=0 AND origin.demo=0 AND a.category='papers' AND origin.category='papers'
            ) WHERE position<=5 ORDER BY article_id, position""", batch)
        for row in rows:
            result[row["article_id"]]["related"].append({key: row[key] for key in ("id", "title", "url")})
    return result


def _record_references(db, article_id, openalex_id, works):
    """Replace an explicitly supplied reference list. Missing fields are not deletions."""
    if not openalex_id or not isinstance(works, list):
        return False
    refs = set()
    for value in works:
        ref = _openalex_id(value)
        if ref and ref != openalex_id:
            refs.add(ref)
            if len(refs) == 100:
                break
    if works and not refs:
        return False
    old = {r[0] for r in db.execute("SELECT openalex_id FROM paper_references WHERE article_id=?", (article_id,))}
    if old == refs:
        return False
    db.execute("DELETE FROM paper_references WHERE article_id=?", (article_id,))
    db.executemany("INSERT INTO paper_references(article_id,openalex_id) VALUES(?,?)",
                   ((article_id, ref) for ref in refs))
    return True


def _title_match(candidate, info, article):
    # Identical names alone (especially short names) are insufficient. Never
    # coalesce two different IDs belonging to the same external namespace.
    if any(info[k] and candidate[k] and info[k] != candidate[k] for k in IDENTIFIERS):
        return False
    authors = json.loads(candidate["authors"])
    if authors and info["authors"]:
        lead = _match_title(authors[0])
        return (lead not in {"", "anonymous", "anonymousauthors", "redacted"}
                and lead == _match_title(info["authors"][0]))
    return len(article["summary"]) >= 80 and candidate["summary"] == article["summary"]


def resolve(db, article, info):
    """Match stable identifiers before title. Never merge two established rows by guess."""
    exact = db.execute("SELECT * FROM articles WHERE id=?", (article["id"],)).fetchone()
    hits = {exact["id"]} if exact else set()
    for key in IDENTIFIERS:
        if info[key]:
            row = db.execute(f"SELECT article_id FROM paper_metadata WHERE {key}<>'' AND {key}=?",
                             (info[key],)).fetchone()
            if row:
                hits.add(row["article_id"])
    if len(hits) > 1:
        # One incoming record bridges two already distinct identities. Neither
        # can safely absorb the other without invalidating bookmarks/snapshots.
        return None, False
    if hits:
        hit = exact or db.execute("SELECT * FROM articles WHERE id=?", (hits.pop(),)).fetchone()
        if hit["category"] != "papers" or hit["demo"]:
            return None, False
        old = db.execute("SELECT * FROM paper_metadata WHERE article_id=?", (hit["id"],)).fetchone()
        if old and any(info[k] and old[k] and old[k] != info[k]
                       for k in ("arxiv_id", "openreview_id", "openalex_id")):
            return None, False
        return hit, True

    title = _match_title(article["title"])
    if len(title) >= 8:
        rows = db.execute("""SELECT m.*,a.summary FROM paper_metadata m JOIN articles a ON a.id=m.article_id
                             WHERE m.title_match=?""", (title,))
        matches = [r["article_id"] for r in rows if _title_match(r, info, article)]
        if len(matches) == 1:
            return db.execute("SELECT * FROM articles WHERE id=?", matches).fetchone(), True
    return None, True


def _combine(previous, incoming):
    merged = dict(previous)
    for key in FIELDS:
        value = incoming[key]
        if value in ("", None, []):
            continue
        if key == "categories":
            merged[key] = sorted(set(previous[key]).union(value))
        elif key == "authors":
            if len(value) > len(previous[key]):
                merged[key] = value
        elif key == "doi" and previous[key].startswith("10.48550/arxiv."):
            merged[key] = value
        elif key in ("citation_count", "review_status") or not previous[key]:
            merged[key] = value
    return merged


def record(db, article_id, article, info, seen_at):
    """Record one observation. Repeats refresh timestamps without reporting new content."""
    incoming_id = info["openalex_id"]
    prior = db.execute("SELECT * FROM paper_metadata WHERE article_id=?", (article_id,)).fetchone()
    if prior:
        info = _combine(_decode(prior), info)
    fields = {k: info[k] for k in FIELDS}
    for key in ("authors", "categories"):
        fields[key] = json.dumps(fields[key], ensure_ascii=False)
    title = db.execute("SELECT title FROM articles WHERE id=?", (article_id,)).fetchone()[0]
    fields["title_match"] = _match_title(title)
    changed = not prior or any(prior[key] != value for key, value in fields.items())
    if not prior:
        db.execute(f"""INSERT INTO paper_metadata (article_id,{','.join(fields)},first_seen_at)
                       VALUES (?,{','.join('?' for _ in fields)},?)""", (article_id, *fields.values(), seen_at))
    elif changed:
        db.execute("UPDATE paper_metadata SET " + ",".join(f"{key}=?" for key in fields) + " WHERE article_id=?",
                   (*fields.values(), article_id))

    raw = article.get("paper") or {}
    changed |= _record_references(db, article_id, incoming_id, raw.get("referenced_works"))
    url = _url(raw.get("source_url")) or article["url"]
    source = article["source"]
    old = db.execute("SELECT url FROM paper_sources WHERE article_id=? AND source=?", (article_id, source)).fetchone()
    db.execute("""INSERT INTO paper_sources(article_id, source, url, first_seen_at, last_seen_at)
                  VALUES (?,?,?,?,?) ON CONFLICT(article_id,source) DO UPDATE
                  SET url=excluded.url, last_seen_at=excluded.last_seen_at""", (article_id, source, url, seen_at, seen_at))
    return changed or not old or old[0] != url


def migrate(db):
    """Backfill only known legacy fields. Migration time is not discovery time."""
    rows = db.execute("""SELECT a.* FROM articles a LEFT JOIN paper_metadata m ON m.article_id=a.id
                         WHERE a.category='papers' AND a.demo=0 AND m.article_id IS NULL
                         ORDER BY length(a.url), a.id""")
    for row in rows:
        article = dict(row)
        info = describe(article)
        # A pre-normalization database can retain two separately bookmarked
        # version URLs. Do not steal an ID from another row or delete either.
        for key in IDENTIFIERS:
            if info[key] and db.execute(f"SELECT 1 FROM paper_metadata WHERE {key}<>'' AND {key}=?",
                                        (info[key],)).fetchone():
                info[key] = ""
        record(db, article["id"], article, info, None)
