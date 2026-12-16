"""Score the frozen retrieval holdout without profile data, network requests or model API calls."""
import argparse
from collections import Counter
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from statistics import fmean
from tempfile import TemporaryDirectory

from app.agent.assistant import Question
from app.ingestion.catalog import Source, make_article
from app.paths import DATA, DATASETS
from app.retrieval.query_plan import plan_query
from app.retrieval.reranker import Reranker
from app.retrieval.vector_index import VectorIndex
from app.storage.store import Store


DATASET = DATASETS / "holdout_v1.json"
SHA256 = "33f9d93e9c76905b399436828f2d16fbe6ec3526e900a1bf0b8a6e3a93cfb822"
DATASET_V2 = DATASETS / "holdout_v2.json"
DATASET_V3 = DATASETS / "holdout_v3.json"
SHA256_V3 = "f1d2b028f7cae43d3b7486489d48146642d4438d04f9dbf47c7db6f5b059b6df"
SHA256_V2 = "eeee87050912487f551446d903b262d94b00b54f662242a42371b1189d2ba54b"


def _dataset_source(dataset):
    if dataset == "v1":
        return DATASET, SHA256
    if dataset == "v2":
        return DATASET_V2, SHA256_V2
    if dataset == "v3":
        return DATASET_V3, SHA256_V3
    raise ValueError(f"Unknown holdout dataset: {dataset}")


def load_holdout(dataset="v1"):
    path, digest = _dataset_source(dataset)
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    if sha256(raw).hexdigest() != digest:
        raise ValueError(f"holdout-{dataset} SHA-256 mismatch. Restore the frozen fixture before running.")
    data = json.loads(raw)
    docs = {d["id"] for d in data["documents"]}
    cases = data["cases"]
    if len(docs) != len(data["documents"]) or len({q["id"] for q in cases}) != len(cases):
        raise ValueError("Duplicate holdout ID")
    for case in cases:
        expected = set(case["expected"])
        if len(expected) != len(case["expected"]) or not expected <= set(case.get("allowed", docs)) <= docs:
            raise ValueError(f"Invalid target or scope in {case['id']}")
    return data


def _corpus(path, documents, index):
    if path.exists():
        raise FileExistsError("Holdout evaluation requires a fresh temporary database")
    store = Store(path, vector_index=index)
    records, ids = [], {}
    for doc in documents:
        record = make_article(Source("holdout", "Synthetic", "", doc["category"]),
                              doc["title"], doc["summary"], f"https://holdout.invalid/{doc['id']}",
                              doc["published"])
        if not record:
            raise ValueError(f"Invalid synthetic document {doc['id']}")
        records.append(record)
        ids[record["id"]] = doc["id"]
    with store.connection() as db:
        # Even filtered-out demo rows would influence BM25 document frequencies.
        db.execute("DELETE FROM article_search WHERE id IN (SELECT id FROM articles WHERE demo=1)")
        db.execute("DELETE FROM articles WHERE demo=1")
        if store._save_articles(db, records) != (len(records), 0):
            raise RuntimeError("Unexpected deduplication in the holdout corpus")
    for doc, record in zip(documents, records, strict=True):
        if doc.get("saved") and not store.bookmark(record["id"], True):
            raise RuntimeError(f"Missing bookmark fixture {doc['id']}")
    if index:
        store.prepare_index()  # Encodes this temporary corpus with local_files_only.
    return store, ids


def summarize(cases, predictions, *, details=False):
    """Macro average per question, keeping empty-target cases out of ranking metrics."""
    recalls, reciprocal, empty, scoped = [], [], [], []
    totals, passed = Counter(), Counter()
    rows = []
    for case, returned in zip(cases, predictions, strict=True):
        actual = returned[:5]
        expected = set(case["expected"])
        missed = expected.difference(actual)
        if expected:
            recalls.append((len(expected) - len(missed)) / len(expected))
            reciprocal.append(next((1 / rank for rank, doc in enumerate(actual, 1) if doc in expected), 0))
        else:
            empty.append(not actual)
        outside = set(actual).difference(case.get("allowed", actual))
        if "allowed" in case:
            scoped.append(not outside)
        complete = (not missed if expected else not actual) and not outside
        totals[case["group"]] += 1
        passed[case["group"]] += int(complete)
        if details:
            rows.append({"id": case["id"], "returned": actual, "missing": sorted(missed),
                         "outside": sorted(outside), "passed": complete})
    result = {
        "positive_cases": len(recalls),
        "hit_at_1": reciprocal.count(1) / len(recalls) if recalls else None,
        "recall_at_5": fmean(recalls) if recalls else None,
        "mrr_at_5": fmean(reciprocal) if reciprocal else None,
        "all_at_5": recalls.count(1) / len(recalls) if recalls else None,
        "no_evidence": {"passed": sum(empty), "cases": len(empty)},
        "scope": {"passed": sum(scoped), "cases": len(scoped)},
        "complete": {"passed": sum(passed.values()), "cases": len(cases)},
        "groups": {g: {"passed": passed[g], "cases": total} for g, total in totals.items()},
    }
    if details:
        result["details"] = rows
    return result


def _score(store, ids, data, *, hybrid, mode, details, compare_guard=False):
    now = datetime.fromisoformat(data["as_of"])
    predictions, backends, pairs = [], Counter(), 0
    filtered, decisions = [], Counter()
    for case in data["cases"]:
        history = [{"role": "user", "content": case["previous"]}] if "previous" in case else []
        question = Question(question=case["question"], history=history)
        stats = {}
        plan = plan_query(question, False, now=now)
        hits = plan.search(store, hybrid=hybrid, diagnostics=stats, limit=5, guard=False)
        if hybrid and stats.get("fallback"):
            raise RuntimeError(f"Hybrid holdout fell back during {case['id']}: {stats['fallback']}")
        if stats.get("rerank_fallback") or (mode == "cross" and stats.get("rerank_count")
                                            and not stats.get("cross_count")):
            raise RuntimeError(f"Reranking fell back during {case['id']}. Check the local model.")
        backends[stats.get("reranker", "off")] += 1
        pairs += stats.get("cross_count", 0)
        predictions.append([ids[row["id"]] for row in hits])
        if compare_guard:
            # Score exactly the same ranked candidates, without a second model invocation.
            kept = plan.screen(hits, stats)
            filtered.append([ids[row["id"]] for row in kept])
            decisions[stats["guard_decision"]] += 1
    if mode != "off" and (not backends[mode] or (mode == "cross" and not pairs)):
        raise RuntimeError(f"No {mode} reranking executed")
    report = summarize(data["cases"], predictions, details=details)
    if compare_guard:
        guarded = summarize(data["cases"], filtered, details=details)
        lost = sum(bool(set(q["expected"]) & set(raw)) and not set(q["expected"]) & set(kept)
                   for q, raw, kept in zip(data["cases"], predictions, filtered, strict=True))
        report["guarded"] = {**guarded, "decisions": dict(decisions), "lost_positive_cases": lost}
    return {**report, "backends": dict(backends), "cross_pairs": pairs}


def run(*, hybrid=False, rerank="off", cache_dir=DATA / "embeddings",
        rerank_dir=DATA / "reranker", details=False, verify_only=False, dataset="v1", compare_guard=False):
    data = load_holdout(dataset)
    _, digest = _dataset_source(dataset)
    report = {"dataset": data["version"], "sha256": digest, "as_of": data["as_of"],
              "documents": len(data["documents"]), "cases": len(data["cases"])}
    if verify_only:
        return report
    with TemporaryDirectory(prefix="frontier-holdout-") as folder:
        index = VectorIndex(cache_dir) if hybrid else None
        store, ids = _corpus(Path(folder) / "holdout.db", data["documents"], index)
        options = {"details": details, "compare_guard": compare_guard}
        results = {"lexical": _score(store, ids, data, hybrid=False, mode="off", **options)}
        if hybrid:
            results["hybrid"] = _score(store, ids, data, hybrid=True, mode="off", **options)
        if rerank != "off":
            store.reranker = Reranker(rerank_dir, rerank)
            label = ("hybrid" if hybrid else "lexical") + "_" + rerank
            results[label] = _score(store, ids, data, hybrid=hybrid, mode=rerank, **options)
        return {**report, "results": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", choices=("v1", "v2", "v3"), default="v1", help="选择冻结留出集，默认使用 v1")
    parser.add_argument("--compare-guard", action="store_true", help="在相同候选上对照过滤前后的召回及拒答")
    parser.add_argument("--hybrid", action="store_true", help="同时评测已缓存的多语言向量索引")
    parser.add_argument("--rerank", choices=("off", "light", "cross"), default="off")
    parser.add_argument("--cache-dir", type=Path, default=DATA / "embeddings")
    parser.add_argument("--rerank-dir", type=Path, default=DATA / "reranker")
    parser.add_argument("--details", action="store_true", help="列出每题返回、缺失与越界的资料编号")
    parser.add_argument("--verify-only", action="store_true", help="只检查留出集指纹和标签，不运行检索")
    args = parser.parse_args()
    output = run(**vars(args))
    print(json.dumps(output, indent=2, ensure_ascii=False))
    if any(item["scope"]["passed"] < item["scope"]["cases"] for item in output.get("results", {}).values()):
        raise SystemExit(1)
