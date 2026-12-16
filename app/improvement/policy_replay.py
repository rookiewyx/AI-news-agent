"""Offline policy replay on synthetic databases only. No live workspace or model API."""
import argparse
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from app.agent.assistant import Question
from app.improvement.evaluate_holdout import _corpus, load_holdout, summarize
from app.paths import DATA, DATASETS
from app.retrieval.query_plan import plan_query
from app.retrieval.reranker import Reranker
from app.retrieval.retrieval_policy import DEFAULT, POLICIES, WINDOW, apply_policy, describe, proposals
from app.retrieval.vector_index import VectorIndex


DEV_DIGEST = "40ecbea86f7412de1f5eddc1d401baf2efbbaa2e3e20b62badd0085ec30189cb"


@dataclass(frozen=True)
class Backend:
    hybrid: bool
    rerank: str
    cache: Path

    @classmethod
    def from_store(cls, store):
        mode = store.reranker.mode if store.reranker else "off"
        if mode == "auto":
            mode = "cross" if (store.reranker.cache_dir / ".ready").is_file() else "light"
        return cls(store.vector_index is not None, mode, store.path.parent)

    @property
    def label(self):
        return ("混合检索" if self.hybrid else "BM25") + {
            "off": "", "light": " + 轻量重排", "cross": " + BGE"}[self.rerank]


def development_data():
    raw = (DATASETS / "policy_dev.json").read_bytes().replace(b"\r\n", b"\n")
    if sha256(raw).hexdigest() != DEV_DIGEST:
        raise ValueError("Invalid policy development fixture")
    return [load_holdout("v1"), load_holdout("v2"), json.loads(raw)]


def _score(policy_id, cases, returned, elapsed, extra_reads):
    metrics = summarize(cases, returned)
    negative = metrics["no_evidence"]
    return {**describe(policy_id), "complete": metrics["complete"]["passed"],
            "recall": metrics["recall_at_5"], "hit_at_1": metrics["hit_at_1"],
            "negative_passed": negative["passed"], "negative_total": negative["cases"],
            "scope_violations": metrics["scope"]["cases"] - metrics["scope"]["passed"],
            "extra_reads": extra_reads, "p95_ms": round(sorted(elapsed)[ceil(.95 * len(cases)) - 1], 2),
            "blockers": []}


def gate(cases, control, trial, baseline, score):
    """Check individual regressions, which can be hidden by a better aggregate."""
    lost, false_positive = 0, 0
    for q, before, after in zip(cases, control, trial, strict=True):
        if q["expected"]:
            lost += bool((set(before) & set(q["expected"])) - set(after))
        else:
            false_positive += bool(not before and after)
    problems = []
    if score["scope_violations"]:
        problems.append("返回了范围外资料")
    if lost:
        problems.append(f"{lost} 题丢失原有正确来源")
    if false_positive:
        problems.append(f"{false_positive} 题新增误召回")
    if score["hit_at_1"] < baseline["hit_at_1"]:
        problems.append("首位命中率下降")
    if score["complete"] <= baseline["complete"]:
        problems.append("完整通过数未提升")
    if score["extra_reads"] > len(cases) * .2:
        problems.append("额外检索超过题数的 20%")
    return problems


def _check_backend(backend, stats):
    if backend.hybrid and stats.get("fallback"):
        raise RuntimeError("Hybrid retrieval unavailable")
    if stats.get("rerank_fallback") or (stats.get("rerank_count") and stats["reranker"] != backend.rerank):
        raise RuntimeError("Reranker unavailable")


def compare(backend, suites, policies, *, stop=None):
    """Use the same raw ranking and inference time for every policy, once per question."""
    cases, reads = [], dict.fromkeys(policies, 0)
    predictions = {key: [] for key in policies}
    elapsed = {key: [] for key in policies}
    index = VectorIndex(backend.cache / "embeddings") if backend.hybrid else None
    reranker = Reranker(backend.cache / "reranker", backend.rerank)
    pairs = 0
    with TemporaryDirectory(prefix="frontier-policies-") as folder:
        for i, suite in enumerate(suites):
            if stop and stop.is_set():
                raise InterruptedError
            db, ids = _corpus(Path(folder) / f"suite{i}.sqlite", suite["documents"], index)
            db.reranker = reranker
            now = datetime.fromisoformat(suite["as_of"])
            for case in suite["cases"]:
                if stop and stop.is_set():
                    raise InterruptedError
                history = [{"role": "user", "content": case["previous"]}] if "previous" in case else []
                plan = plan_query(Question(question=case["question"], history=history), False, now=now)
                stats = {}
                start = perf_counter()
                window = plan.search(db, hybrid=backend.hybrid, diagnostics=stats, guard=False, limit=WINDOW)
                common_ms = (perf_counter() - start) * 1000
                _check_backend(backend, stats)
                pairs += stats.get("cross_count", 0)
                cases.append(case)
                for key in policies:
                    signals = dict(stats)
                    start = perf_counter()
                    kept = apply_policy(plan, db, key, window, signals)
                    elapsed[key].append(common_ms + (perf_counter() - start) * 1000)
                    predictions[key].append([ids[row["id"]] for row in kept])
                    reads[key] += signals["extra_reads"]
    if backend.rerank == "cross" and not pairs:
        raise RuntimeError("No cross-encoder pairs")
    scores = [_score(key, cases, predictions[key], elapsed[key], reads[key]) for key in policies]
    for score in scores[1:]:
        score["blockers"] = gate(cases, predictions[policies[0]], predictions[score["id"]], scores[0], score)
    return {"backend": backend.label, "cases": len(cases), "cross_pairs": pairs,
            "datasets": [s["version"] for s in suites], "baseline": scores[0], "candidates": scores[1:]}


def optimize(backend, active, priority, *, stop=None):
    """Local experience can rank passing policies, never waive a regression."""
    policies = [active, *proposals(active, priority)]
    result = compare(backend, development_data(), policies, stop=stop)
    for score in result["candidates"]:
        feature, = set(POLICIES[score["id"]]) - set(POLICIES[active])
        votes = priority.get(feature, 0)
        gain = score["complete"] - result["baseline"]["complete"]
        # Bounded multiplier [1, 2). A smaller gain cannot win on feedback alone
        # when the raw gain of the competing candidate is twice as large.
        score.update(votes=votes, utility=gain * (1 + votes / (votes + 5)))
    allowed = [s for s in result["candidates"] if not s["blockers"]]
    result["winner"] = max(allowed, key=lambda s: s["utility"], default=None)
    return {**result, "priority": priority}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hybrid", action="store_true")
    parser.add_argument("--rerank", choices=("off", "light", "cross"), default="light")
    parser.add_argument("--cache", type=Path, default=DATA)
    parser.add_argument("--active", choices=POLICIES, default=DEFAULT)
    parser.add_argument("--validate", choices=POLICIES, help="固定一个策略，与当前策略在 v3 上对照，不参与选择或发布")
    args = parser.parse_args()
    backend = Backend(args.hybrid, args.rerank, args.cache)
    if args.validate:
        if args.validate == args.active:
            parser.error("Select a different validation policy")
        result = compare(backend, [load_holdout("v3")], [args.active, args.validate])
    else:
        result = optimize(backend, args.active, {})
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if any(s["scope_violations"] for s in [result["baseline"], *result["candidates"]]):
        raise SystemExit(1)
