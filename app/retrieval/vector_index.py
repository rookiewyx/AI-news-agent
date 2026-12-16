"""Optional local multilingual embeddings with a SQLite vector cache."""
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from threading import Lock

from app.paths import DATA


MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
ENCODING = f"{MODEL}|v1"
BACKFILL_BATCH = 32
MAX_COSINE_DISTANCE = 0.72
SCHEMA = """
CREATE TABLE IF NOT EXISTS article_vectors (
    article_id TEXT PRIMARY KEY REFERENCES articles(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    embedding BLOB NOT NULL
);
"""


def fingerprint(title, summary):
    return sha256(f"{ENCODING}|{title}\n{summary}".encode()).hexdigest()


def load_extension(db):
    import sqlite_vec

    if not hasattr(db, "enable_load_extension"):
        raise RuntimeError("This Python build does not support SQLite extensions")
    db.enable_load_extension(True)
    try:
        sqlite_vec.load(db)
    finally:
        db.enable_load_extension(False)
    return sqlite_vec


@dataclass
class VectorIndex:
    cache_dir: Path
    _engine: object = field(default=None, init=False, repr=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)

    def _model(self, *, download=False):
        if self._engine is None:
            from fastembed import TextEmbedding
            self._engine = TextEmbedding(model_name=MODEL, cache_dir=str(self.cache_dir), threads=2,
                                         local_files_only=not download)
        return self._engine

    def encode(self, texts):
        with self._lock:
            return list(self._model().embed(texts, batch_size=32))

    def prepare(self):
        with self._lock:
            try:
                model = self._model()
            except (OSError, ValueError):
                model = self._model(download=True)
            dimensions = next(model.embed(["前沿资讯"])).shape[0]
            (self.cache_dir / ".ready").touch()
            return dimensions

    def query_blob(self, db, query):
        """Only encode the question. Document indexing runs separately."""
        vec = load_extension(db)
        try:
            vector, = self.encode([query])
        except Exception as error:
            # ONNX providers raise different native exception types per platform.
            raise RuntimeError("Local query encoder unavailable") from error
        return vec.serialize_float32(vector)

    def fill(self, db, *, on_progress=None, stop=None):
        """Commit one batch at a time. No write lock is held during model inference."""
        vec = load_extension(db)
        cursor = 0
        while True:
            indexed, total = db.execute(
                "SELECT (SELECT count(*) FROM article_vectors), (SELECT count(*) FROM articles)"
            ).fetchone()
            progress = {"indexed": indexed, "total": total}
            if on_progress:
                on_progress(progress)
            if stop and stop.is_set():
                return progress
            if indexed == total:
                if self._engine is None:
                    self.encode(["前沿资讯"])  # Warm a persisted index's query encoder on startup.
                return progress
            missing = db.execute(
                """SELECT rowid, id, title, summary FROM articles a
                   WHERE rowid > ? AND NOT EXISTS (SELECT 1 FROM article_vectors WHERE article_id=a.id)
                   ORDER BY rowid LIMIT ?""", (cursor, BACKFILL_BATCH)
            ).fetchall()
            if not missing:
                cursor = 0  # A refresh invalidated an earlier row during encoding.
                continue
            cursor = missing[-1]["rowid"]
            vectors = self.encode([f"{row['title']}\n{row['summary']}" for row in missing])
            # A revision may have arrived while the old text was being encoded.
            values = [
                (fingerprint(row["title"], row["summary"]), vec.serialize_float32(vector),
                 row["id"], row["title"], row["summary"])
                for row, vector in zip(missing, vectors, strict=True)
            ]
            with db:
                db.executemany(
                    """INSERT INTO article_vectors(article_id, fingerprint, embedding)
                       SELECT id, ?, ? FROM articles WHERE id=? AND title=? AND summary=?
                       ON CONFLICT(article_id) DO NOTHING""", values,
                )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="下载并验证本地多语言向量模型")
    parser.add_argument("--cache-dir", type=Path, default=DATA / "embeddings")
    options = parser.parse_args()
    print(f"Local embedding ready: {VectorIndex(options.cache_dir).prepare()} dimensions")
