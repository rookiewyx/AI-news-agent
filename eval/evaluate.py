"""Run synthetic regression tests or a local collected-corpus diagnostic without a model API."""
import argparse
import asyncio
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
import sqlite3
from statistics import fmean
from tempfile import TemporaryDirectory
from time import perf_counter

from app.agent.assistant import Assistant, Question
from app.ingestion.catalog import SHANGHAI, Source, make_article
from app.paths import DATA, DATASETS
from app.retrieval.evidence_check import bind_claims
from app.retrieval.query_plan import plan_query
from app.retrieval.reranker import Reranker
from app.retrieval.vector_index import VectorIndex
from app.storage.store import Store
from app.tools.research_tools import cite


RERANK_DIR = DATA / "reranker"


def metrics(ranks):
    if not ranks:
        raise ValueError("No labeled cases matched this corpus")
    hits = sum(bool(rank) for rank in ranks)
    return {"hits": hits, "cases": len(ranks), "recall_at_5": hits / len(ranks),
            "hit_at_1": ranks.count(1) / len(ranks),
            "mrr_at_5": sum(1/rank for rank in ranks if rank) / len(ranks)}


def rank(articles, target):
    return next((n for n, row in enumerate(articles, 1) if row["id"] == target), None)


def search(store, request, strategy, diagnostics=None):
    plan = plan_query(request, False)
    diagnostics = diagnostics if diagnostics is not None else {}
    if strategy == "shared_query":
        # Control: the previous behaviour used BM25 keywords for both routes.
        rows = store.find(**plan.scope.store_filters(), query=plan.lexical, limit=5,
                          hybrid=True, diagnostics=diagnostics)
    else:
        rows = plan.search(store, hybrid=strategy == "hybrid", diagnostics=diagnostics)
    if strategy != "lexical" and plan.lexical and diagnostics.get("fallback"):
        raise RuntimeError(f"Hybrid evaluation fell back to BM25: {diagnostics['fallback']}")
    return rows


def strategies(store, rerank, rerank_dir):
    # Assistant also reads Store.vector_index, so isolate the BM25-only configuration.
    yield "lexical", "lexical", Store(store.path) if store.vector_index else store
    if store.vector_index:
        store.prepare_index()
        yield "shared_query", "shared_query", store
        yield "hybrid", "hybrid", store
    if rerank != "off":
        ranked = Store(store.path, vector_index=store.vector_index, reranker=Reranker(rerank_dir, rerank))
        yield "reranked", "hybrid" if store.vector_index else "lexical", ranked


def latency(samples):
    return {"mean": round(fmean(samples), 3),
            "p95": round(sorted(samples)[ceil(.95 * len(samples)) - 1], 3)}


def score(store, strategy, comparisons):
    """Measure labeled requests only, including the first model load, excluding index build."""
    ranks, times, probes = [], [], []
    mode = store.reranker.mode if store.reranker else "off"
    for request, target in comparisons:
        stats = {}
        start = perf_counter()
        rows = search(store, request, strategy, stats)
        times.append((perf_counter() - start) * 1000)
        ranks.append(rank(rows, target))
        probes.append(stats)
        if mode == "cross" and (stats.get("rerank_fallback") or
                                (stats.get("rerank_count") and not stats.get("cross_count"))):
            reason = stats.get("rerank_fallback") or "no_scores"
            raise RuntimeError(f"Cross-encoder evaluation failed: {reason}. Check --rerank-dir.")

    report = {**metrics(ranks), "latency_ms": latency(times)}
    if mode != "off":
        pairs = sum(p.get("cross_count", 0) for p in probes)
        if mode == "cross" and not pairs:
            raise RuntimeError("No cross-encoder inference ran. Check the corpus and candidate counts.")
        report.update(
            baseline=strategy, requested=mode,
            # No result, a single candidate and date-only browsing require no reranking.
            backends=dict(Counter(p.get("reranker", "off") for p in probes)),
            fallbacks=dict(Counter(p["rerank_fallback"] for p in probes if p.get("rerank_fallback"))),
            cross_pairs=pairs, changed=sum(bool(p.get("rerank_changed")) for p in probes),
            rerank_ms=latency([p.get("rerank_ms", 0) for p in probes]),
        )
    return report, ranks


def collected(database, cache_dir, *, rerank="light", rerank_dir=RERANK_DIR):
    """Only read public article fields. Neither user history nor the live index is touched."""
    labels = json.loads((DATASETS / "collected.json").read_text(encoding="utf-8"))
    negatives = json.loads((DATASETS / "cases.json").read_text(encoding="utf-8"))["refusals"]
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        source.row_factory = sqlite3.Row
        records = [dict(r, topics=json.loads(r["topics"])) for r in source.execute(
            "SELECT * FROM articles WHERE demo=0 ORDER BY id")]
    fingerprint = sha256(json.dumps(records, sort_keys=True).encode()).hexdigest()
    with TemporaryDirectory(prefix="radar-collected-") as folder:
        store = Store(Path(folder) / "bench.db", vector_index=VectorIndex(cache_dir))
        with store.connection() as db:
            inserted, _ = store._save_articles(db, records)
            if inserted != len(records):
                raise RuntimeError("Corpus changed during import")
        targets = {row["title"]: row["id"] for row in records}
        results, missing, comparisons = [], [], []
        for item in labels:
            target = targets.get(item["target"])
            if not target:
                missing.append(item["target"])
                continue
            comparisons.append((Question(question=item["question"]), target))
            results.append({**item, "rank": {}})
        if not results:
            raise ValueError("当前资讯库没有标注的目标文章，请按本地文章调整 eval/datasets/collected.json")
        report = {}
        for name, strategy, configured in strategies(store, rerank, rerank_dir):
            report[name], ranks = score(configured, strategy, comparisons)
            for result, pos in zip(results, ranks, strict=True):
                result["rank"][name] = pos
        # A second stage cannot turn an empty candidate list into a hit.
        counts = {q: len(search(store, Question(question=q), "hybrid")) for q in negatives}
        return {"articles": len(records), "sha256": fingerprint, "missing_targets": missing,
                **report,
                "guards": {"passed": sum(n == 0 for n in counts.values()), "cases": len(counts)},
                "negative_hits": counts, "queries": results}


def run(cache_dir=None, *, rerank="light", rerank_dir=RERANK_DIR):
    cases = json.loads((DATASETS / "cases.json").read_text(encoding="utf-8"))
    with TemporaryDirectory(prefix="radar-eval-") as folder:
        index = VectorIndex(cache_dir) if cache_dir else None
        store = Store(Path(folder) / "bench.sqlite3", vector_index=index)
        moment = datetime.now(SHANGHAI).replace(hour=12, minute=0, second=0, microsecond=0)
        source = {"key": "eval", "name": "Fixture", "state": "ok"}
        records = {
            entry["id"]: make_article(
                Source("eval", "Fixture", "", entry["category"]), entry["title"], entry["summary"],
                f"https://fixture.invalid/{entry['id']}", (moment - timedelta(days=entry["age"])).isoformat(),
            )
            for entry in cases["documents"]
        }
        store.refresh_report([(source, list(records.values()))], 0, "eval")
        comparisons = [(Question(question=q), expected) for expected, queries in cases["retrieval"].items() for q in queries]
        comparisons.extend(
            (Question(question=case["question"], history=[{"role": "user", "content": case["previous"]}]), case["expected"])
            for case in cases["followup"]
        )

        labeled = [(req, records[target]["id"]) for req, target in comparisons]
        report, guards = {}, []
        for name, strategy, configured in strategies(store, rerank, rerank_dir):
            report[name], ranks = score(configured, strategy, labeled)
            report[name]["misses"] = [{"query": req.question, "expected": target}
                                      for (req, target), pos in zip(comparisons, ranks, strict=True) if not pos]
            if strategy == "shared_query":
                continue  # Historical retrieval control, not an Assistant configuration.
            for case in cases["guards"]:
                rows = search(configured, Question(question=case["question"]), strategy)
                guards.append(records[case["absent"]]["id"] not in {row["id"] for row in rows})
            agent = Assistant(configured)
            for query in cases["refusals"]:
                reply = asyncio.run(agent.run(Question(question=query)))
                guards.append(not reply["evidence"] and "没有检索到相关证据" in reply["answer"])
        evidence = cite([records["rag"] | {"demo": False}])
        for case in cases["citations"]:
            answer = {"claims": [{"text": "检索系统使用倒数排名融合。", "references": [
                {"number": case["number"], "quote": case["quote"]},
            ]}]}
            accepted, _ = bind_claims(json.dumps(answer), evidence)
            guards.append(bool(accepted) == case["valid"])
        report["guards"] = {"passed": sum(guards), "cases": len(guards)}
        report["total_cases"] = len(comparisons) + len(guards)
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hybrid", action="store_true")
    parser.add_argument("--collected", type=Path, metavar="DATABASE",
                        help="只读本地库，在临时索引对比旧查询、双路查询与 BM25")
    parser.add_argument("--cache-dir", type=Path, default=DATA / "embeddings")
    parser.add_argument("--rerank", choices=("off", "light", "cross", "auto"), default="light",
                        help="单独评测重排。cross 必须实际完成本地交叉编码推理")
    parser.add_argument("--rerank-dir", type=Path, default=RERANK_DIR)
    parser.add_argument("--min-recall", type=float, default=0.0)
    options = parser.parse_args()
    settings = {"rerank": options.rerank, "rerank_dir": options.rerank_dir}
    report = (collected(options.collected, options.cache_dir, **settings) if options.collected
              else run(options.cache_dir if options.hybrid else None, **settings))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    selected = report.get("hybrid", report["lexical"])
    if (report["guards"]["passed"] != report["guards"]["cases"]
            or selected["recall_at_5"] < options.min_recall
            or report.get("reranked", selected)["recall_at_5"] < options.min_recall
            or report.get("missing_targets")):
        raise SystemExit(1)
