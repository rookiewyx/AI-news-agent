"""Run a fixed, synthetic benchmark without external model credentials."""
import asyncio
from datetime import datetime, timedelta
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from assistant import Assistant, Question
from catalog import SHANGHAI, Source, make_article
from evidence_check import bind_claims
from research_tools import cite
from store import Store
from vector_index import VectorIndex


ROOT = Path(__file__).resolve().parent


def run(cache_dir=None):
    cases = json.loads((ROOT / "eval" / "cases.json").read_text(encoding="utf-8"))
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
        assistant = Assistant(store, None, None)
        comparisons = [(Question(question=q), expected) for expected, queries in cases["retrieval"].items() for q in queries]
        comparisons.extend(
            (Question(question=case["question"], history=[{"role": "user", "content": case["previous"]}]), case["expected"])
            for case in cases["followup"]
        )

        def score(hybrid):
            misses = [
                {"query": request.question, "expected": expected}
                for request, expected in comparisons
                if records[expected]["id"] not in {
                    row["id"] for row in assistant.retrieve_articles(request, False, hybrid=hybrid)
                }
            ]
            return {"hits": len(comparisons) - len(misses), "cases": len(comparisons),
                    "recall_at_5": (len(comparisons) - len(misses)) / len(comparisons), "misses": misses}

        report = {"lexical": score(False)}
        if index:
            # Check the real runtime up front so the hybrid score cannot silently be a fallback score.
            index.encode(["本地评测"])
            report["hybrid"] = score(True)
            with store.connection() as db:
                if not db.execute("SELECT 1 FROM article_vectors LIMIT 1").fetchone():
                    raise RuntimeError("Hybrid evaluation did not build its vector index")
        guards = []
        for case in cases["guards"]:
            ids = {row["id"] for row in assistant.retrieve_articles(Question(question=case["question"]), False)}
            guards.append(records[case["absent"]]["id"] not in ids)
        evidence = cite([records["rag"] | {"demo": False}])
        for case in cases["citations"]:
            answer = {"claims": [{"text": "检索系统使用倒数排名融合。", "references": [
                {"number": case["number"], "quote": case["quote"]},
            ]}]}
            accepted, _ = bind_claims(json.dumps(answer), evidence)
            guards.append(bool(accepted) == case["valid"])
        lexical_assistant = Assistant(Store(store.path), None, None)
        for query in cases["refusals"]:
            reply = asyncio.run(lexical_assistant.run(Question(question=query)))
            guards.append(not reply["evidence"] and "没有检索到相关证据" in reply["answer"])
        report["guards"] = {"passed": sum(guards), "cases": len(guards)}
        report["total_cases"] = len(comparisons) + len(guards)
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hybrid", action="store_true")
    parser.add_argument("--cache-dir", type=Path, default=ROOT / "data" / "embeddings")
    parser.add_argument("--min-recall", type=float, default=0.0)
    options = parser.parse_args()
    report = run(options.cache_dir if options.hybrid else None)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    selected = report.get("hybrid", report["lexical"])
    if report["guards"]["passed"] != report["guards"]["cases"] or selected["recall_at_5"] < options.min_recall:
        raise SystemExit(1)
