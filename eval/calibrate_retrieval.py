"""Offline guard sensitivity study. No credentials, test-suite labels or live policy writes."""
from datetime import datetime
from itertools import product
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from app.agent.assistant import Question
from app.improvement.evaluate_holdout import _corpus, summarize
from app.improvement.policy_replay import Backend, _check_backend, development_data
from app.paths import DATA
from app.retrieval.evidence_guard import MAX_DISTANCE, MIN_LOGIT, guard_rows
from app.retrieval.query_plan import plan_query
from app.retrieval.reranker import Reranker
from app.retrieval.vector_index import VectorIndex


GRID = list(product((MAX_DISTANCE, .44, .48, .54), (MIN_LOGIT, -5., -2., -1.5)))


def replay(cases, windows, params):
    returned = []
    for question, rows, stats, ids in windows:
        kept = guard_rows(question, rows, dict(stats), max_distance=params[0], min_logit=params[1])
        returned.append([ids[r["id"]] for r in kept])
    metrics = summarize(cases, returned)
    return {"max_distance": params[0], "min_logit": params[1],
            "complete": metrics["complete"]["passed"], "recall": metrics["recall_at_5"],
            "negative": metrics["no_evidence"]["passed"],
            "violations": metrics["scope"]["cases"] - metrics["scope"]["passed"]}, returned


def calibrate(cases, windows):
    baseline, original = replay(cases, windows, GRID[0])
    results = []
    for params in GRID:
        summary, predictions = replay(cases, windows, params)
        regressions = sum(bool((set(before) & set(q["expected"])) - set(after))
                          or bool(not q["expected"] and not before and after)
                          for q, before, after in zip(cases, original, predictions, strict=True))
        summary["regressions"] = regressions
        results.append(summary)
    safe = [s for s in results if not s["violations"] and not s["regressions"]
            and s["complete"] > baseline["complete"]]
    return {"cases": len(cases), "negatives": sum(not c["expected"] for c in cases),
            "baseline": baseline, "proposal": max(safe, key=lambda s: s["complete"], default=None),
            "grid": results}


def main():
    suites = development_data()
    cases, windows = [], []
    backend = Backend(True, "cross", DATA)
    index, reranker = VectorIndex(DATA / "embeddings"), Reranker(DATA / "reranker", "cross")
    with TemporaryDirectory() as folder:
        for i, suite in enumerate(suites):
            db, ids = _corpus(Path(folder) / f"{i}.db", suite["documents"], index)
            db.reranker = reranker
            for case in suite["cases"]:
                history = [{"role": "user", "content": case["previous"]}] if "previous" in case else []
                plan = plan_query(Question(question=case["question"], history=history), False,
                                  now=datetime.fromisoformat(suite["as_of"]))
                stats = {}
                rows = plan.search(db, diagnostics=stats, guard=False)
                _check_backend(backend, stats)
                windows.append((plan.target or plan.semantic, rows, stats, ids))
                cases.append(case)
    if not any(w[2].get("cross_count") for w in windows):
        raise RuntimeError("No cross-encoder scores")
    print(json.dumps({"datasets": [s["version"] for s in suites], **calibrate(cases, windows)}, indent=2))


if __name__ == "__main__":
    main()
