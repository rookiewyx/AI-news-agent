"""User-authored notes. Only opt-in, bounded recall may leave the local notebook."""
from __future__ import annotations

from datetime import datetime, timedelta
from hashlib import sha256
import re
import math
from typing import Literal
from itertools import islice
from unicodedata import normalize
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.ingestion.catalog import SHANGHAI
from app.retrieval.evidence_guard import IGNORED
from app.retrieval.retrieval import CHINESE_STOP, segmented
from app.security.content import risky_note
from app.security.privacy import contains_sensitive
from app.storage.store import STOP, Store


MAX_NOTES_PER_TURN = 3
NOTE_CHARS = 400
RECALL_CANDIDATES = 32
RECALL_STOP = STOP | CHINESE_STOP | IGNORED | {
    "请问", "比较", "对比", "分析", "总结", "消息", "最新消息", "新进展", "最新进展", "版本", "笔记",
    "please", "version", "update", "updates",
}
# Preserve short version numbers that the general-purpose FTS tokenizer splits off.
IDENTIFIER = re.compile(r"(?<![a-z0-9])[a-z][a-z0-9]*(?:[-_.][a-z0-9]+)*(?: [vr]?\d{1,2}(?:\.\d+)*(?![a-z0-9]))?",
                        re.I | re.ASCII)
ENABLED_KEY = "memory_enabled"
SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_notes (
    seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, fingerprint TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL, content TEXT NOT NULL, pinned INTEGER NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, exclude_from_recall INTEGER NOT NULL DEFAULT 0
);
CREATE VIRTUAL TABLE IF NOT EXISTS memory_search USING fts5(title, content);
"""
CITATION = re.compile(r"[\[［]\s*\d+\s*[\]］]")


class MemoryNote(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    title: str = Field(min_length=1, max_length=120, pattern=r"^[^\x00-\x1f]+$")
    content: str = Field(min_length=1, max_length=3000, pattern=r"^[^\x00]+$")
    pinned: bool = False
    exclude_from_recall: bool = False
    kind: Literal["semantic", "procedural", "episodic"] = "semantic"
    ttl_days: int = Field(default=0, ge=0, le=3650)
    semantic_recall: bool = False
    expected_update: str | None = Field(default=None, max_length=64)


class NoteError(Exception):
    def __init__(self, status_code, detail):
        super().__init__(detail)
        self.status_code, self.detail = status_code, detail


def _normalized(text):
    return " ".join(normalize("NFKC", text).casefold().split())


def _terms(query, *, recall):
    words = re.findall(r"[^\W_]+", segmented(_normalized(query)))
    if recall:
        words = [w for w in words if len(w) > 1 and w not in RECALL_STOP and not w.isdigit()]
    return list(dict.fromkeys(words))[:24]


def _identifiers(query):
    words = IDENTIFIER.findall(" ".join(normalize("NFKC", query).split()))
    names = [w for w in words if len(w) > 1 and w.lower() not in RECALL_STOP]
    # Preserve both sides of comparisons. Otherwise a plain word like "performance"
    # should not be enough to recall a note for a different model version.
    if not re.search(r"\b(?:vs|versus|compare)\b|比较|对比|相比|区别|异同|、", query, re.I):
        names = [w for w in names if not w.isalpha() or not w.islower()] or names
    return list(dict.fromkeys(w.lower() for w in names))[:24]


def _identifier_pattern(name):
    # The FTS phrase "gpt 5" also matches "GPT-5.1". Verify the original text.
    pattern = r"[-_ ]+".join(re.escape(part) for part in re.split("[-_ ]", name))
    return re.compile(r"(?<![a-z0-9])" + pattern + r"(?![a-z0-9]|\.\d)")


def _excluded(row):
    # A read-only process can stay open while another process upgrades the database.
    return "exclude_from_recall" in row.keys() and bool(row["exclude_from_recall"])


def _screen(row):
    """Check the complete note before excerpt selection, including legacy notes."""
    raw = {"title": row["title"], "content": row["content"]}
    title = CITATION.sub("", row["title"]).strip()
    lines = (line for line in row["content"].splitlines() if not re.match(r"^\s*证据\s*[\[［]", line))
    body = CITATION.sub("", "\n".join(lines)).strip()
    cleaned = {"title": title, "content": body}
    # Removing old citations can join parts of a credential or instruction.
    versions = (raw,) if raw == cleaned else (raw, cleaned)
    if any(contains_sensitive(note["title"] + "\n" + note["content"]) for note in versions):
        return cleaned, "sensitive"
    if any(risky_note(note) for note in versions):
        return cleaned, "instruction"
    if "expires_at" in row.keys() and row["expires_at"] and row["expires_at"] <= datetime.now(SHANGHAI).isoformat():
        return cleaned, "expired"
    return cleaned, "user" if _excluded(row) else None


def _view(row):
    _, reason = _screen(row)
    fields = {key: row[key] for key in ("id", "title", "content", "created_at", "updated_at")}
    for key, default in (("kind", "semantic"), ("ttl_days", 0), ("expires_at", ""), ("semantic_recall", 0)):
        fields[key] = row[key] if key in row.keys() else default
    fields["semantic_recall"] = bool(fields["semantic_recall"])
    return dict(fields, pinned=bool(row["pinned"]), exclude_from_recall=_excluded(row), local_only_reason=reason)


def _context_entry(note, words, patterns):
    title, body = note["title"], note["content"]
    original = _normalized(body)
    budget = NOTE_CHARS - len(title)
    if len(body) > budget:
        # Prefer an excerpt around the matching term even in a long saved answer.
        text = normalize("NFKC", body).casefold()
        identifiers = [m.start() for p in patterns if (m := p.search(text))]
        hit = min(identifiers) if identifiers else min((text.index(w) for w in words if w in text), default=0)
        start = min(max(0, hit - budget // 3), len(body) - budget + 2)
        end = start + budget - 2
        body = ("…" if start else "") + body[start:end] + ("…" if end < len(body) else "")
    return {"title": title, "content": body}, original


def _eligible(rows, words, patterns):
    for row in rows:
        note, reason = _screen(row)
        if reason is None:
            yield _context_entry(note, words, patterns)


class MemoryStore:
    def __init__(self, store: Store):
        self.store = store
        with store.connection() as db:
            if not store.read_only:
                db.executescript(SCHEMA)
                db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(memory_notes)")}
            self.available = bool(columns)
            if "exclude_from_recall" not in columns and not store.read_only:
                db.execute("ALTER TABLE memory_notes ADD COLUMN exclude_from_recall INTEGER NOT NULL DEFAULT 0")
                columns.add("exclude_from_recall")
            if not store.read_only:
                for name, decl in (("kind", "TEXT DEFAULT 'semantic'"), ("ttl_days", "INTEGER DEFAULT 0"),
                                   ("expires_at", "TEXT DEFAULT ''"), ("semantic_recall", "INTEGER DEFAULT 0")):
                    if name not in columns:
                        db.execute(f"ALTER TABLE memory_notes ADD COLUMN {name} {decl}")
                        columns.add(name)
            # Keep user exclusions outside the recall candidate limit where the column exists.
            self._recall_filter = "n.exclude_from_recall=0" if "exclude_from_recall" in columns else "1"
            self.semantic_available = "semantic_recall" in columns
            if "expires_at" in columns:
                self._recall_filter += " AND (n.expires_at='' OR julianday(n.expires_at)>julianday('now'))"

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

    def suggest(self, question):
        """Draft only from explicit user preferences, never infer from generated answers."""
        if not self.enabled() or contains_sensitive(question) or risky_note({"title": "", "content": question}):
            return None
        match = re.search(r"(?:我(?:长期|一直|更)?(?:偏好|喜欢|关注|主要使用)|以后请|请记住我)([^。！？\n]{2,160})", question)
        if not match:
            return None
        content = match[0].strip()
        procedural = bool(re.search(r"回答|格式|表格|列出|语言|中文|英文|先说|输出", content))
        title = "回答偏好" if procedural else "研究关注" if "关注" in content else "个人偏好"
        return {"title": title, "kind": "procedural" if procedural else "semantic", "content": content}

    def save(self, note: MemoryNote, note_id: str | None = None) -> dict:
        """An identical create is idempotent. Only an explicit edit can change pin status."""
        self._require_writable()
        normalized = (_normalized(note.title), _normalized(note.content))
        key = sha256("\0".join(normalized).encode()).hexdigest()
        title, content = map(segmented, normalized)
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            now = datetime.now(SHANGHAI).isoformat()
            existing = db.execute("SELECT * FROM memory_notes WHERE fingerprint=?", (key,)).fetchone()
            old = None
            if note_id is None:
                if existing:
                    if note.exclude_from_recall and not existing["exclude_from_recall"]:
                        raise NoteError(409, "已有相同的记忆，请编辑原记忆并勾选仅本地")
                    return _view(existing)
                note_id = uuid4().hex
                seq = db.execute("""INSERT INTO memory_notes(id,fingerprint,title,content,pinned,created_at,updated_at,
                                                           exclude_from_recall) VALUES(?,?,?,?,?,?,?,?)""",
                                 (note_id, key, note.title, note.content, note.pinned, now, now,
                                  note.exclude_from_recall)).lastrowid
            else:
                old = db.execute("SELECT * FROM memory_notes WHERE id=?", (note_id,)).fetchone()
                if not old:
                    raise NoteError(404, "找不到这条记忆")
                if note.expected_update is not None and note.expected_update != old["updated_at"]:
                    raise NoteError(409, "记忆已被更新，请重新打开并核对内容")
                if existing and existing["id"] != note_id:
                    raise NoteError(409, "已存在相同的记忆")
                seq = old["seq"]
                # Older clients do not know this field. Omission cannot clear a restriction.
                excluded = (note.exclude_from_recall if "exclude_from_recall" in note.model_fields_set
                            else old["exclude_from_recall"])
                db.execute("""UPDATE memory_notes SET fingerprint=?, title=?, content=?, pinned=?, updated_at=?,
                              exclude_from_recall=? WHERE seq=?""",
                           (key, note.title, note.content, note.pinned, now, excluded, seq))
                db.execute("DELETE FROM memory_search WHERE rowid=?", (seq,))
            def setting(name):
                return old[name] if old and name not in note.model_fields_set else getattr(note, name)
            days = setting("ttl_days")
            expiry = (datetime.fromisoformat(now)+timedelta(days=days)).isoformat() if days else ""
            if old and "ttl_days" not in note.model_fields_set:
                expiry = old["expires_at"]
            db.execute("UPDATE memory_notes SET kind=?,ttl_days=?,expires_at=?,semantic_recall=? WHERE seq=?",
                       (setting("kind"), days, expiry, setting("semantic_recall"), seq))
            db.execute("INSERT INTO memory_search(rowid,title,content) VALUES(?,?,?)", (seq, title, content))
            return _view(db.execute("SELECT * FROM memory_notes WHERE id=?", (note_id,)).fetchone())

    def delete(self, note_id: str) -> bool:
        self._require_writable()
        with self.store.connection() as db:
            db.execute("DELETE FROM memory_search WHERE rowid=(SELECT seq FROM memory_notes WHERE id=?)",
                       (note_id,))
            return bool(db.execute("DELETE FROM memory_notes WHERE id=?", (note_id,)).rowcount)

    def _matches(self, db, words, *, recall):
        if not words:
            return ()
        expression = " OR ".join(f'"{w}"' for w in words)
        # SQLite BM25 scores are negative. Give recent edits a small boost.
        return db.execute(f"""SELECT n.* FROM memory_search JOIN memory_notes n ON n.seq=memory_search.rowid
                              WHERE memory_search MATCH ? AND (?=0 OR (n.pinned=0 AND {self._recall_filter}))
                              ORDER BY n.pinned DESC,
                                       bm25(memory_search, 4, 1) * (1 + 0.1 /
                                         (1 + max(0, julianday('now') - julianday(n.updated_at)) / 30)),
                                       n.updated_at DESC, n.seq DESC LIMIT ?""",
                          (expression, recall, RECALL_CANDIDATES if recall else -1))

    def list(self, query: str = "") -> list[dict]:
        if not self.available:
            return []
        with self.store.connection() as db:
            if query.strip():
                rows = self._matches(db, _terms(query, recall=False), recall=False)
            else:
                rows = db.execute("SELECT * FROM memory_notes ORDER BY pinned DESC, updated_at DESC, seq DESC")
            return [_view(row) for row in rows]

    def _ranked(self, db, words, names, patterns):
        # Keep BM25, recency and insertion order as stable tie breakers. Scoring
        # only what can leave the notebook avoids matches on stripped citations.
        ranked = []
        rows = self._matches(db, names or words, recall=True)
        for entry, original in _eligible(rows, words, patterns):
            visible = _normalized(entry["title"] + "\n" + entry["content"])
            matches = sum(bool(p.search(visible)) for p in patterns)
            if patterns and not matches:
                continue
            coverage = sum(w in visible for w in words)
            if matches or coverage:
                ranked.append(((matches, coverage), entry, original))
        for _, entry, original in sorted(ranked, key=lambda item: item[0], reverse=True):
            yield entry, original

    def _semantic(self, db, query, words, patterns):
        # Opt-in per note. Never embed private notes or relax explicit version checks.
        index = self.store.vector_index
        if not self.semantic_available or not index or not words or patterns or contains_sensitive(query):
            return
        rows = db.execute(f"""SELECT n.* FROM memory_notes n WHERE n.semantic_recall=1 AND n.pinned=0
                           AND {self._recall_filter} ORDER BY updated_at DESC LIMIT 16""")
        candidates = list(_eligible(rows, words, patterns))
        if not candidates:
            return
        try:
            q, *vectors = index.encode([query] + [entry["title"]+" "+entry["content"] for entry,_ in candidates])
            ranked = []
            for i, v in enumerate(vectors):
                norm = math.hypot(*q)*math.hypot(*v)
                score = sum(x * y for x, y in zip(q, v, strict=True)) / norm if norm else 0
                if score >= .70:
                    ranked.append((score,i))
        except Exception:
            return
        for _, i in sorted(ranked, reverse=True):
            yield candidates[i]

    def context(self, query: str) -> list[dict]:
        """Return excerpts as untrusted preferences only, without evidence IDs or note metadata."""
        if not self.available:
            return []
        with self.store.connection() as db:
            db.execute("BEGIN")
            if self.store._read(db, ENABLED_KEY, False) is not True:
                return []
            words = _terms(query, recall=True)
            names = _identifiers(query)
            patterns = [_identifier_pattern(name) for name in names]
            pinned = db.execute(f"""SELECT n.* FROM memory_notes n WHERE pinned=1 AND {self._recall_filter}
                                    ORDER BY updated_at DESC, seq DESC""")
            results, seen = [], set()
            pins = _eligible(pinned, words, patterns)
            # Always leave a slot for topical hits, including when three unrelated pins exist.
            for entries in (islice(pins, 2), self._ranked(db, words, names, patterns),
                            self._semantic(db, query, words, patterns), pins):
                for entry, original in entries:
                    key = _normalized(entry["content"])
                    if not key or original in seen or key in seen:
                        continue
                    results.append(entry)
                    seen.update((key, original))
                    if len(results) == MAX_NOTES_PER_TURN:
                        return results
            return results
