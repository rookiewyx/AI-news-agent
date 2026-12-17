"""Check snapshot-local evidence membership on fixed, versioned arXiv excerpts."""
from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from app.paths import DATASETS
from app.storage.store import Store
from app.workflow import claim_evidence, paper_comparison
from eval import evaluate_research


FINGERPRINT = "6c3edd3997a7eca2919aa205a929ce640524ed8fe8eafe9ab3ee77f9b8d7493c"


def _expected(source, label, number):
    # The answer key never comes from the extractor or the comparison under test.
    return dict(number=number, revision=label["revision"], kind=label["kind"], url=source["url"],
                ordinal=0, locator="摘要", section="摘要", quote=source["excerpt"],
                **{k: label.get(k, "") for k in ("metric", "dataset", "value", "unit")})


def _rejects_tamper(rows, ids, expected, changes):
    altered = deepcopy(rows)
    findings = altered[expected["number"] - 1]["findings"]
    fact = findings["results"][0] if expected["kind"] == "result" else findings[expected["kind"]]
    fact.update(changes)
    try:
        paper_comparison.compare(altered, ids)
    except paper_comparison.ComparisonError:
        return True
    return False


def evaluate():
    text = (DATASETS / "claims_v1.json").read_text(encoding="utf-8")
    if sha256(text.encode()).hexdigest() != FINGERPRINT:
        raise ValueError("Unexpected claim task fingerprint")
    tasks = json.loads(text)
    articles, sources = evaluate_research._corpus()  # Verifies the original excerpt fingerprint as well.
    totals, hits, misses = Counter(), Counter(), {}

    def check(key, metric, correct):
        totals[metric] += 1
        if correct:
            hits[metric] += 1
        else:
            misses.setdefault(key, []).append(metric)

    with TemporaryDirectory() as folder:
        store = Store(Path(folder) / "claims.sqlite3")
        with store.connection() as db:
            store._save_articles(db, list(articles.values()))

        for index, report in enumerate(tasks["reports"], 1):
            ids = [articles[label["source"]]["id"] for label in report]
            rows, output = paper_comparison.analyze(store, ids)
            expected = {label["source"]: _expected(sources[label["source"]], label, n)
                        for n, label in enumerate(report, 1)}
            claims = output.get("claims", [])
            # One full excerpt per source here. Extra or duplicated claims must also fail.
            check(f"group-{index}", "inventory", len(claims) == len(expected)
                  and len({c.get("id") for c in claims if c.get("id")}) == len(expected))
            for key, candidate in expected.items():
                matches = [c for c in claims if all(type(c.get(k)) is type(v) and c[k] == v
                                                    for k, v in candidate.items())]
                check(key, "binding", len(matches) == 1)
                check(key, "supported", claim_evidence.supports(output, candidate) is True)
                short = {k: candidate[k] for k in ("number", "revision", "quote")}
                check(key, "minimal", claim_evidence.supports(output, short) is True)

            for case in tasks["reject"]:
                if case["source"] not in expected:
                    continue
                base = expected[case["source"]]
                candidate = base | case.get("replace", {})
                if "omit" in case:
                    del candidate[case["omit"]]
                check(case["id"], "rejected", claim_evidence.supports(output, candidate) is False)
                if case["id"] in tasks["tamper"]:
                    check(case["id"], "snapshot", _rejects_tamper(rows, ids, base, case["replace"]))

            # Keep all texts unchanged. Only the local citation addresses rotate.
            _, rotated = paper_comparison.analyze(store, ids[1:] + ids[:1])
            for key, old in expected.items():
                new = old | {"number": old["number"] - 1 or len(ids)}
                check(key, "renumbered", claim_evidence.supports(rotated, old) is False
                      and claim_evidence.supports(rotated, new) is True)

    scores = {metric: {"hits": hits[metric], "total": totals[metric]} for metric in sorted(totals)}
    return {"dataset_sha256": FINGERPRINT, "excerpts_sha256": evaluate_research.FINGERPRINT,
            "scope": "exact citation membership on short arXiv excerpts", "papers": len(articles),
            "scores": scores, "misses": misses, "passed": not misses}


if __name__ == "__main__":
    report = evaluate()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["passed"]:
        raise SystemExit(1)
