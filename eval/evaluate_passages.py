"""Read-only, local paragraph retrieval probe on four version-pinned arXiv documents."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from app.agent.assistant import Assistant, Question
from app.retrieval.retrieval import segmented

from app.retrieval.passages import candidates, rank
from app.retrieval.reranker import Reranker
from app.retrieval.vector_index import VectorIndex
from app.storage.store import PAPER_STOP, Store, terms

CASES = [
    ("2611.03743", 2, 118, "个人记忆系统如何处理图像等多模态信息"),
    ("2612.02770", 1, 39, "审计机制能否检测动机、选择测试、验证提供者"),
    ("2608.01739", 2, 272, "元数据修复仅限于哪些记忆设置"),
    ("2611.38998", 2, 555, "每折默认的任务尝试次数和轮数上限是多少"),
    ("2611.03743", 2, 95, "离线构建记忆和在线生成回答分别用了哪些模型"),
    ("2611.03743", 2, 14, "有效记忆选择子集的两项初步研究"),
    ("2612.02770", 1, 43, "结果发布前固定哪三份记录"),
    ("2612.02770", 1, 55, "编译器支持哪些有界标量与伯努利观测"),
    ("2608.01739", 2, 149, "解析器如何去除重复改写并规范化非负先验值"),
    ("2608.01739", 2, 251, "残差路由器的权重衰减与梯度裁剪设置"),
    ("2611.38998", 2, 3, "如何追踪症状并进行结构化故障诊断"),
    ("2611.38998", 2, 4, "多个专用智能体如何并行分工解决复杂任务"),
]


def isolated(path, cache):
    """Build a throwaway four-paper index, including for databases predating body vectors."""
    with TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "passages.sqlite3", vector_index=VectorIndex(cache / "embeddings"),
                      reranker=Reranker(cache / "reranker", mode="cross"))
        versions = dict.fromkeys((paper, revision) for paper, revision, _, _ in CASES)
        fingerprints = {}
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as source, store.connection() as db:
            source.row_factory = sqlite3.Row
            source.execute("BEGIN")
            for paper, revision in versions:
                article = source.execute("SELECT * FROM articles WHERE url=? AND revision=? AND demo=0",
                                         ("https://arxiv.org/abs/"+paper, revision)).fetchone()
                if not article:
                    raise ValueError(f"Missing article {paper}v{revision}")
                key = article["id"]
                if store._save_articles(db, [dict(article, topics=json.loads(article["topics"]))]) != (1, 0):
                    raise ValueError(f"Could not isolate {paper}")
                doc = source.execute("""SELECT article_id,revision,format,url,chunks,characters,sha256,fetched_at
                                        FROM paper_documents WHERE article_id=? AND revision=?""", (key, revision)).fetchone()
                if not doc:
                    raise ValueError(f"Missing full text for {paper}v{revision}")
                fingerprints[paper] = doc["sha256"]
                db.execute("INSERT INTO paper_documents VALUES (?,?,?,?,?,?,?,?)", tuple(doc))
                parts = source.execute("""SELECT id,article_id,ordinal,section,locator,text,url
                                          FROM paper_passages WHERE article_id=? ORDER BY ordinal""", (key,)).fetchall()
                if len(parts) != doc["chunks"]:
                    raise ValueError(f"Incomplete full text for {paper}")
                db.executemany("INSERT INTO paper_passages VALUES (?,?,?,?,?,?,?)", parts)
                db.executemany("INSERT INTO paper_search(rowid,section,body) VALUES (?,?,?)",
                               [(p["id"], segmented(p["section"]), segmented(p["text"])) for p in parts])
        store.prepare_index()
        results = evaluate(store.path, cache, store.vector_index, store.reranker)
        assistant = Assistant(store)
        ranks = []
        for paper, revision, ordinal, query in CASES:
            stats = {}
            hits = assistant.retrieve_articles(Question(question=query), False, diagnostics=stats)
            if stats.get("passage_fallback") or stats.get("rerank_fallback") or stats.get("fallback"):
                raise RuntimeError("Unexpected application fallback")
            ranks.append(next((i for i, row in enumerate(hits, 1) if row["url"].endswith(paper)
                               and row["revision"] == revision and row.get("passage", {}).get("ordinal") == ordinal), None))
        with store.connection() as db:
            parents = db.execute("SELECT count(*) FROM paper_passages").fetchone()[0]
            children = db.execute("SELECT count(*) FROM paper_passage_vectors").fetchone()[0]
        return {"document_sha256": fingerprints, "parents": parents, "children": children, "candidates": results,
                "application": {"recall_at_5": sum(r is not None for r in ranks) / len(ranks), "ranks": ranks}}


def evaluate(path, cache, index=None, cross=None):
    index = index or VectorIndex(cache / "embeddings")
    cross = cross or Reranker(cache / "reranker", mode="cross")
    scores = {key: [] for key in ("bm25", "dense", "rrf", "rerank")}
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        urls = sorted({"https://arxiv.org/abs/"+case[0] for case in CASES})
        scope = "a.demo=0 AND a.url IN (?,?,?,?)"
        for paper, version, ordinal, query in CASES:
            gold = db.execute("""SELECT p.id FROM paper_passages p JOIN articles a ON a.id=p.article_id
                WHERE a.demo=0 AND a.url=? AND a.revision=? AND p.ordinal=?""",
                ("https://arxiv.org/abs/"+paper, version, ordinal)).fetchone()
            if not gold:
                raise ValueError("Missing pinned document or paragraph")
            diagnostics = {}
            lexical = " OR ".join(f'"{t}"' for t in terms(query) if t.lower() not in PAPER_STOP)
            words, dense = candidates(db, lexical, scope, urls, query_blob=lambda: index.query_blob(db, query), stats=diagnostics)
            if diagnostics.get("passage_fallback"):
                raise RuntimeError(diagnostics)
            fused = rank(query, words, dense)
            stats = {}
            ranked = cross.rerank(query, fused, lexical=words, dense=dense, diagnostics=stats)
            if len(fused)>1 and stats.get("reranker") != "cross":
                raise RuntimeError("Cross-encoder unavailable")
            for name, group in zip(scores, (words, dense, fused, ranked)):
                scores[name].append(next((i for i,r in enumerate(group,1) if r["id"]==gold[0]), None))
    return {k: {"recall_at_5": sum(i is not None and i<=5 for i in v)/len(v), "ranks_at_40": v}
            for k,v in scores.items()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("data/radar.sqlite3"))
    parser.add_argument("--cache", type=Path, default=Path("data"))
    parser.add_argument("--isolated", action="store_true", help="Rebuild a temporary corpus and run application retrieval")
    args = parser.parse_args()
    runner = isolated if args.isolated else evaluate
    print(json.dumps(runner(args.database, args.cache), indent=2))
