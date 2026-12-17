"""Replay short, versioned arXiv abstract excerpts offline. No DB, model or network."""
from collections import Counter
from hashlib import sha256
import json

from app.paths import DATASETS
from app.workflow.paper_extract import extract


FINGERPRINT = "08bb050dd50e43813f3ad8eb47df3a2572fb82add99219e8c4e27d2ba7395236"


def _score(case, output, hits, totals, errors, misses):
    key, excerpt = case["id"], case["excerpt"]

    def check(name, ok):
        totals[name] += 1
        if ok:
            hits[name] += 1
        else:
            misses.setdefault(key, []).append(name)

    results = output["results"]
    facts = [f for f in [output["method"], output["limitation"], *results] if f]
    for fact in facts:
        anchored = fact["ordinal"] == 0 and bool(fact["quote"].strip()) and fact["quote"] in excerpt
        check("anchors", anchored)
        if not anchored:
            errors.append(key + "/source")

    # Each input is a single continuous excerpt. No work title or label reaches the extractor.
    if case["kind"] == "method":
        check("method", bool(output["method"]) and output["method"]["quote"] == excerpt)
    else:
        check("result_quotes", any(r["quote"] == excerpt for r in results))

    labelled = [f for f in facts if any(f[k] for k in ("dataset", "metric", "value", "unit"))]
    if case["kind"] != "measurement":
        if case["kind"] in ("gain", "range"):
            check("non_point", not labelled)
        if labelled:
            errors.append(key + "/unexpected_measurement")
        return

    expected = case["expected"]
    correct = exact = False
    for row in labelled:
        if (row not in results or row["metric"].casefold() != expected["metric"].casefold()
                or row["value"] != expected["value"] or row["unit"] != expected["unit"]
                or expected["value"] not in row["quote"]):
            errors.append(key + "/measurement")
            continue
        correct = True
        if row["dataset"].casefold() == expected["dataset"].casefold():
            exact = True
        elif row["dataset"]:
            errors.append(key + "/dataset")
    check("measurements", correct)
    check("with_dataset", exact)


def evaluate():
    text = (DATASETS / "comparison_real_v1.json").read_text(encoding="utf-8")
    if sha256(text.encode()).hexdigest() != FINGERPRINT:
        raise ValueError("Unexpected arXiv excerpt fixture fingerprint")
    cases = json.loads(text)["cases"]
    hits, totals, errors, misses = Counter(), Counter(), [], {}
    for case in cases:
        _score(case, extract(case["excerpt"], []), hits, totals, errors, misses)
    scores = {k: {"hits": hits[k], "total": totals[k]} for k in sorted(totals)}
    return {"dataset_sha256": FINGERPRINT, "papers": len(cases), "scores": scores,
            "errors": errors, "misses": misses, "passed": not errors and not misses}


if __name__ == "__main__":
    report = evaluate()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["passed"]:
        raise SystemExit(1)
