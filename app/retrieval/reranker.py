"""Second-stage ranking of already authorized article candidates."""
import argparse
from math import isfinite
from pathlib import Path
import re
from threading import Lock
from time import perf_counter
from unicodedata import normalize

from app.paths import DATA
from app.retrieval.retrieval import chinese_terms


MODEL = "BAAI/bge-reranker-v2-m3-int8"
CROSS_LIMIT = 8
CROSS_CHARS = 1200
IDENTIFIER = re.compile(r"[a-z0-9]+(?:[-._][a-z0-9]+)*")
STOP = frozenset("what which this that how the a an is are of or and for in on with to about "
                 "news latest today 论文 发布 今天 昨天 本周 最近 哪篇 有没有 模型".split())


def _text(value):
    return normalize("NFKC", value).casefold()


def _tokens(text):
    # "DeepSeek" should also match the family name in "DeepSeek-R1".
    return set(IDENTIFIER.findall(text)) | set(re.findall(r"[a-z0-9]+", text))


def _document(row):
    # sqlite3.Row supports named lookup but not .get().
    passage = row["passage"] if "passage" in row.keys() else None
    excerpt = f"{passage.get('section', '')} {passage.get('text', '')}" if passage else ""
    return f"{row['title']}\n{excerpt}\n{row['summary']}".strip()


def _cross_text(row):
    # A long paper title or heading must not consume the entire CPU inference budget.
    parts = [row["title"][:120]]
    if "passage" in row.keys() and (passage := row["passage"]):
        parts.append(f"{passage.get('section', '')[:50]} {passage['text']}")
    else:
        parts.append(row["summary"])
        return "\n".join(parts).strip()[:300]
    return "\n".join(parts).strip()[:CROSS_CHARS]


def _light(query, candidates, lexical, dense):
    """Re-score rather than sum another RRF list. Missing retrieval signals contribute zero."""
    text = _text(query)
    latin = {word for word in IDENTIFIER.findall(text) if len(word) > 1 and not word.isdigit()} - STOP
    chinese = set(chinese_terms(text)) - STOP
    # A versioned identifier like Qwen2.5-7B must not match Qwen2.5-72B by prefix.
    versions = {term for term in latin if re.search("[0-9]", term)}
    width = max(1, len(latin) + len(chinese))
    keyword = {r["id"]: 3 / (3 + i) for i, r in enumerate(lexical)}
    semantic = {}
    for i, r in enumerate(dense):
        proximity = max(0.0, 1 - r["distance"]) if "distance" in r.keys() else 0
        semantic[r["id"]] = .27 * 3 / (3 + i) + .23 * proximity

    def score(row):
        title, body = _text(row["title"]), _text(_document(row))
        title_terms, terms = _tokens(title), _tokens(body)
        title_hits = len(latin & title_terms) + sum(term in title for term in chinese)
        hits = len(latin & terms) + sum(term in body for term in chinese)
        exact = len(versions & terms) / max(1, len(versions))
        return (.18 * keyword.get(row["id"], 0) + semantic.get(row["id"], 0)
                + (.28 * title_hits + .26 * hits) / width + .55 * exact)

    # Stable ties keep the incoming RRF order.
    return sorted(candidates, key=score, reverse=True)


def _load(cache, *, download=False):
    from fastembed.rerank.cross_encoder import TextCrossEncoder

    return TextCrossEncoder(model_name=MODEL, cache_dir=str(cache.resolve()), threads=2,
                            cuda=False, local_files_only=not download)


def _scores(engine, query, texts):
    scores = [float(s) for s in engine.rerank(query[:300], texts, batch_size=3)]
    if len(scores) != len(texts) or not all(isfinite(s) for s in scores):
        raise ValueError("Cross-encoder returned incomplete or invalid scores")
    return scores


class Reranker:
    def __init__(self, cache_dir: Path | None = None, mode="auto"):
        if mode not in {"auto", "light", "cross", "off"}:
            raise ValueError("Reranker mode must be auto, light, cross or off")
        self.mode = mode
        self.cache_dir = cache_dir or DATA / "reranker"
        self._engine = None
        self._lock = Lock()

    def prepare(self):
        """Explicit setup only. Mark ready only after inference succeeds."""
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        with self._lock:
            engine = _load(self.cache_dir, download=True)
            _scores(engine, "论文检索", ["信息检索研究", "城市交通"])
            (self.cache_dir / ".ready").write_text(MODEL, encoding="utf-8")
            self._engine = engine

    def _cross(self, query, rows, stats):
        if not self._lock.acquire(blocking=False):
            stats["rerank_fallback"] = "model_busy"
            return rows
        try:
            if self._engine is None:
                self._engine = _load(self.cache_dir)
            top = rows[:CROSS_LIMIT]
            scores = _scores(self._engine, query, [_cross_text(r) for r in top])
            stats.update(reranker="cross", cross_count=len(top))
            order = sorted(range(len(top)), key=scores.__getitem__, reverse=True)
            stats["cross_scores"] = [scores[i] for i in order]
            return [top[i] for i in order] + rows[CROSS_LIMIT:]
        except Exception:
            # Optional ONNX backends raise their own exception types. Keep the full light list.
            stats["rerank_fallback"] = "model_unavailable"
            return rows
        finally:
            self._lock.release()

    def rerank(self, query, candidates, *, lexical=(), dense=(), diagnostics=None):
        start = perf_counter()
        stats = diagnostics if diagnostics is not None else {}
        stats.update(reranker="off", rerank_count=0, cross_count=0, rerank_fallback="")
        rows = list(candidates)
        if self.mode != "off" and query.strip() and len(rows) > 1:
            rows = _light(query, rows, lexical, dense)
            stats.update(reranker="light", rerank_count=len(rows))
            if self.mode == "cross" or (self.mode == "auto" and (self.cache_dir / ".ready").is_file()):
                rows = self._cross(query, rows, stats)
        stats.update(rerank_changed=rows != candidates, rerank_ms=round((perf_counter() - start) * 1000, 3))
        return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="下载并验证可选的本地多语言交叉编码器")
    parser.add_argument("--cache-dir", type=Path, default=DATA / "reranker")
    options = parser.parse_args()
    Reranker(options.cache_dir).prepare()
    print(f"Local reranker ready: {MODEL}")
