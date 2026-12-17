"""Revision-scoped paragraph retrieval. Child windows vote for their original citable parent."""
from __future__ import annotations

from hashlib import sha256
import sqlite3

from app.ingestion import paper_text
from app.retrieval.retrieval import reciprocal_rank
from app.retrieval.vector_index import ENCODING, BACKFILL_BATCH, MAX_COSINE_DISTANCE
from app.security.content import risky_evidence

VERSION = ENCODING + "|body-section-title-420-v1"
SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_passage_vectors (
    passage_id INTEGER NOT NULL REFERENCES paper_passages(id) ON DELETE CASCADE,
    child INTEGER NOT NULL, version TEXT NOT NULL, fingerprint TEXT NOT NULL, embedding BLOB NOT NULL,
    PRIMARY KEY(passage_id,child)
);
CREATE TRIGGER IF NOT EXISTS invalidate_passage_title AFTER UPDATE OF title ON articles
WHEN new.title != old.title BEGIN
    DELETE FROM paper_passage_vectors WHERE passage_id IN
      (SELECT id FROM paper_passages WHERE article_id=old.id);
END;
CREATE TRIGGER IF NOT EXISTS invalidate_passage_text AFTER UPDATE OF text,section ON paper_passages BEGIN
    DELETE FROM paper_passage_vectors WHERE passage_id=old.id;
END;
"""


def children(row):
    # Body first, so long headings cannot crowd out the match. No synthetic text in citations.
    text = row["text"]
    for start in range(0, len(text), 360):
        yield f"{text[start:start+420]}\n{row['section'][:60]}\n{row['title'][:96]}"
        if start + 420 >= len(text):
            break


def fill(db, index, vec, stop=None):
    with db:
        db.execute("DELETE FROM paper_passage_vectors WHERE version!=?", (VERSION,))
    cursor = 0
    while not (stop and stop.is_set()):
        rows = db.execute("""SELECT p.id,p.text,p.section,a.title,d.sha256,d.revision
            FROM paper_passages p JOIN articles a ON a.id=p.article_id
            JOIN paper_documents d ON d.article_id=a.id AND d.revision=a.revision
            WHERE p.id>? AND NOT EXISTS (SELECT 1 FROM paper_passage_vectors v WHERE v.passage_id=p.id)
            ORDER BY p.id LIMIT ?""", (cursor, BACKFILL_BATCH)).fetchall()
        if not rows:
            return
        cursor = rows[-1]["id"]
        batch = [(row, child, text) for row in rows for child, text in enumerate(children(row))]
        encoded = index.encode([t for _, _, t in batch])
        # A reparse can reuse integer rowids while the encoder is running.
        values = [(i, VERSION, sha256((VERSION + t).encode()).hexdigest(), vec.serialize_float32(v),
                   r["id"], r["text"], r["section"], r["title"], r["sha256"], r["revision"])
                  for (r, i, t), v in zip(batch, encoded, strict=True)]
        with db:
            db.executemany("""INSERT OR IGNORE INTO paper_passage_vectors
                 SELECT p.id,?,?,?,? FROM paper_passages p JOIN articles a ON a.id=p.article_id
                 JOIN paper_documents d ON d.article_id=a.id AND d.revision=a.revision
                 WHERE p.id=? AND p.text=? AND p.section=? AND a.title=? AND d.sha256=? AND d.revision=?""", values)


_JOIN = """ FROM paper_passages p JOIN paper_documents d ON d.article_id=p.article_id
            JOIN articles a ON a.id=d.article_id AND a.revision=d.revision
            LEFT JOIN bookmarks b ON b.article_id=a.id """


def candidates(db, lexical, scope, args, *, query_blob=None, limit=40, stats=None):
    stats = stats if stats is not None else {}
    select = f"SELECT p.id,a.title,a.summary,{paper_text._FIELDS}"
    words = []
    if lexical:
        rows = paper_text.matching_passages(db, lexical, scope=scope, args=args)
        words = [paper_text.passage_candidate(row) for row in rows.fetchmany(limit)]
        rows.close()
    dense = []
    if query_blob:
        try:
            pending = db.execute("SELECT 1" + _JOIN + f"""WHERE ({scope}) AND NOT EXISTS
                (SELECT 1 FROM paper_passage_vectors v WHERE v.passage_id=p.id AND v.version=?) LIMIT 1""",
                (*args, VERSION)).fetchone()
            if pending:
                stats["passage_fallback"] = "index_warming"
            elif db.execute("SELECT 1" + _JOIN + f"WHERE ({scope}) LIMIT 1", args).fetchone():
                blob = query_blob()
                rows = db.execute(select + ",min(vec_distance_cosine(v.embedding,?)) distance" +
                    _JOIN + f"""JOIN paper_passage_vectors v ON v.passage_id=p.id
                    WHERE ({scope}) AND v.version=? GROUP BY p.id HAVING distance<=?
                    ORDER BY distance,p.id LIMIT ?""", (blob, *args, VERSION, MAX_COSINE_DISTANCE, limit))
                dense = [dict(paper_text.passage_candidate(r), distance=r["distance"]) for r in rows]
        except (ImportError, OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            stats["passage_error"] = type(error).__name__
            stats["passage_fallback"] = "dense_unavailable"
    stats["passage_dense_hits"] = len(dense)
    return words, dense


def rank(query, words, dense, reranker=None, limit=40):
    distances = {r["id"]: r["distance"] for r in dense}
    rows = [r for r in reciprocal_rank(words, dense) if not risky_evidence(r)][:limit]
    if reranker and rows:
        rows = reranker.rerank(query, rows, lexical=words, dense=dense)
    for r in rows:
        if r["id"] in distances:
            r["distance"] = distances[r["id"]]
    return rows
