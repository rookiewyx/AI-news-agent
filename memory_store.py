"""User-authored notes. Only opt-in, bounded recall may leave the local notebook."""
from __future__ import annotations

from datetime import datetime, timedelta
from hashlib import sha256
import re
from unicodedata import normalize
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from catalog import SHANGHAI
from retrieval import CHINESE_STOP, segmented
from store import STOP, Store


MAX_NOTES_PER_TURN = 3
NOTE_CHARS = 400
ENABLED_KEY = "memory_enabled"
SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_notes (
    seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, fingerprint TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL, content TEXT NOT NULL, pinned INTEGER NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS memory_search USING fts5(title, content);
"""
FIELDS = "n.id, n.title, n.content, n.pinned, n.created_at, n.updated_at"
CITATION = re.compile(r"[\[［]\s*\d+\s*[\]］]")


class MemoryNote(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    title: str = Field(min_length=1, max_length=120, pattern=r"^[^\x00-\x1f]+$")
    content: str = Field(min_length=1, max_length=3000, pattern=r"^[^\x00]+$")
    pinned: bool = False


class NoteError(Exception):
    def __init__(self, status_code, detail):
        super().__init__(detail)
        self.status_code, self.detail = status_code, detail


def _normalized(text):
    return " ".join(normalize("NFKC", text).casefold().split())


def _terms(query, *, recall):
    words = re.findall(r"[^\W_]+", segmented(_normalized(query)))
    if recall:
        words = [w for w in words if len(w) > 1 and w not in STOP and w not in CHINESE_STOP]
    return list(dict.fromkeys(words))[:24]


def _view(row):
    return dict(row, pinned=bool(row["pinned"]))


def _context_entry(row, words):
    # Old evidence numbers must never be confused with the current turn's source IDs.
    title = CITATION.sub("", row["title"]).strip()
    lines = (line for line in row["content"].splitlines() if not re.match(r"^\s*证据\s*[\[［]", line))
    body = CITATION.sub("", "\n".join(lines)).strip()
    budget = NOTE_CHARS - len(title)
    if len(body) > budget:
        # Prefer an excerpt around the matching term even in a long saved answer.
        text = normalize("NFKC", body).casefold()
        hit = min((text.index(w) for w in words if w in text), default=0)
        start = min(max(0, hit - budget // 3), len(body) - budget + 2)
        end = start + budget - 2
        body = ("…" if start else "") + body[start:end] + ("…" if end < len(body) else "")
    return {"title": title, "content": body}


class MemoryStore:
    def __init__(self, store: Store):
        self.store = store
        with store.connection() as db:
            if not store.read_only:
                db.executescript(SCHEMA)
            self.available = bool(db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='memory_notes'"
            ).fetchone())

    def _require_writable(self):
        if self.store.read_only:
            raise NoteError(403, "当前为只读工作区")

    def enabled(self) -> bool:
        return self.available and self.store.read(ENABLED_KEY, False) is True

    def set_enabled(self, value: bool) -> bool:
        self._require_writable()
        if type(value) is not bool:
            raise NoteError(422, "请明确选择是否启用记忆")
        with self.store.connection() as db:
            self.store._set(db, ENABLED_KEY, value)
        return value

    def save(self, note: MemoryNote, note_id: str | None = None) -> dict:
        """An identical create is idempotent. Only an explicit edit can change pin status."""
        self._require_writable()
        normalized = (_normalized(note.title), _normalized(note.content))
        key = sha256("\0".join(normalized).encode()).hexdigest()
        title, content = map(segmented, normalized)
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            now = datetime.now(SHANGHAI).isoformat()
            existing = db.execute(f"SELECT {FIELDS} FROM memory_notes n WHERE fingerprint=?", (key,)).fetchone()
            if note_id is None:
                if existing:
                    return _view(existing)
                note_id = uuid4().hex
                seq = db.execute("""INSERT INTO memory_notes(id,fingerprint,title,content,pinned,created_at,updated_at)
                                    VALUES(?,?,?,?,?,?,?)""",
                                 (note_id, key, note.title, note.content, note.pinned, now, now)).lastrowid
            else:
                old = db.execute("SELECT seq FROM memory_notes WHERE id=?", (note_id,)).fetchone()
                if not old:
                    raise NoteError(404, "找不到这条记忆")
                if existing and existing["id"] != note_id:
                    raise NoteError(409, "已存在相同的记忆")
                seq = old["seq"]
                db.execute("""UPDATE memory_notes SET fingerprint=?, title=?, content=?, pinned=?, updated_at=?
                              WHERE seq=?""", (key, note.title, note.content, note.pinned, now, seq))
                db.execute("DELETE FROM memory_search WHERE rowid=?", (seq,))
            db.execute("INSERT INTO memory_search(rowid,title,content) VALUES(?,?,?)", (seq, title, content))
            return _view(db.execute(f"SELECT {FIELDS} FROM memory_notes n WHERE id=?", (note_id,)).fetchone())

    def delete(self, note_id: str) -> bool:
        self._require_writable()
        with self.store.connection() as db:
            db.execute("DELETE FROM memory_search WHERE rowid=(SELECT seq FROM memory_notes WHERE id=?)",
                       (note_id,))
            return bool(db.execute("DELETE FROM memory_notes WHERE id=?", (note_id,)).rowcount)

    @staticmethod
    def _matches(db, words, *, recall):
        if not words:
            return ()
        expression = " OR ".join(f'"{w}"' for w in words)
        cutoff = (datetime.now(SHANGHAI) - timedelta(days=30)).isoformat()
        # SQLite BM25 scores are negative. Give recent edits a small boost.
        return db.execute(f"""SELECT {FIELDS} FROM memory_search JOIN memory_notes n ON n.seq=memory_search.rowid
                              WHERE memory_search MATCH ? AND (?=0 OR n.pinned=0)
                              ORDER BY n.pinned DESC,
                                       bm25(memory_search, 4, 1) * CASE WHEN n.updated_at >= ? THEN 1.1 ELSE 1 END,
                                       n.updated_at DESC, n.seq DESC""", (expression, recall, cutoff))

    def list(self, query: str = "") -> list[dict]:
        if not self.available:
            return []
        with self.store.connection() as db:
            if query.strip():
                rows = self._matches(db, _terms(query, recall=False), recall=False)
            else:
                rows = db.execute(f"""SELECT {FIELDS} FROM memory_notes n
                                      ORDER BY pinned DESC, updated_at DESC, seq DESC""")
            return [_view(row) for row in rows]

    def context(self, query: str) -> list[dict]:
        """Return excerpts as untrusted preferences only, without evidence IDs or note metadata."""
        if not self.available:
            return []
        with self.store.connection() as db:
            db.execute("BEGIN")
            if self.store._read(db, ENABLED_KEY, False) is not True:
                return []
            words = _terms(query, recall=True)
            pinned = db.execute(f"""SELECT {FIELDS} FROM memory_notes n WHERE pinned=1
                                    ORDER BY updated_at DESC, seq DESC""")
            results, seen = [], set()
            for rows in (pinned, self._matches(db, words, recall=True)):
                for row in rows:
                    entry = _context_entry(row, words)
                    key = _normalized(entry["content"])
                    if not key or key in seen:
                        continue
                    results.append(entry)
                    seen.add(key)
                    if len(results) == MAX_NOTES_PER_TURN:
                        return results
            return results
