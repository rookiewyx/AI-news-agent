"""Optional local multilingual embeddings with a SQLite vector cache."""
from dataclasses import dataclass, field
from hashlib import sha256
import logging
from pathlib import Path
from threading import Lock


MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DENSE_CANDIDATES = 512
BACKFILL_BATCH = 64
MAX_COSINE_DISTANCE = 0.72
logger = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS article_vectors (
    article_id TEXT PRIMARY KEY REFERENCES articles(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    embedding BLOB NOT NULL
);
"""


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

    def rank(self, db, query, articles, *, limit):
        import sqlite_vec

        documents = {
            row["id"]: f"{row['title']}\n{row['summary']}"
            for row in articles
        }
        if not documents:
            return []
        ids = list(documents)
        placeholders = ",".join("?" for _ in ids)
        present = {row["article_id"]: row["fingerprint"] for row in db.execute(
            f"SELECT article_id, fingerprint FROM article_vectors WHERE article_id IN ({placeholders})", ids
        )}
        fingerprints = {key: sha256(f"{MODEL}|v1|{value}".encode()).hexdigest()
                        for key, value in documents.items()}
        stale = [key for key in ids if fingerprints[key] != present.get(key)]
        missing = stale[:BACKFILL_BATCH]
        pending = set(stale[BACKFILL_BATCH:])
        available = [key for key in ids if key not in pending]
        query_vector, *new_vectors = self.encode([query, *(documents[key] for key in missing)])
        db.enable_load_extension(True)
        try:
            sqlite_vec.load(db)
        finally:
            db.enable_load_extension(False)
        db.executemany(
            """INSERT INTO article_vectors VALUES (?, ?, ?) ON CONFLICT(article_id)
               DO UPDATE SET fingerprint=excluded.fingerprint, embedding=excluded.embedding""",
            [(key, fingerprints[key], sqlite_vec.serialize_float32(vector))
             for key, vector in zip(missing, new_vectors, strict=True)],
        )
        ready = ",".join("?" for _ in available)
        ordered = db.execute(
            f"""SELECT article_id, vec_distance_cosine(embedding, ?) AS distance
                FROM article_vectors WHERE article_id IN ({ready}) AND distance <= ?
                ORDER BY distance, article_id LIMIT ?""",
            (sqlite_vec.serialize_float32(query_vector), *available, MAX_COSINE_DISTANCE, limit),
        )
        by_id = {article["id"]: article for article in articles}
        return [by_id[row["article_id"]] for row in ordered]


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="下载并验证本地多语言向量模型")
    parser.add_argument("--cache-dir", type=Path, default=Path("data/embeddings"))
    options = parser.parse_args()
    print(f"Local embedding ready: {VectorIndex(options.cache_dir).prepare()} dimensions")
