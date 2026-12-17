"""Offline audit regression on synthetic tables and excerpts. No retrieval, model or network."""
from collections import Counter
from hashlib import sha256
from html import escape
import json

from app.ingestion.paper_text import _parse
from app.paths import DATASETS
from app.workflow.evidence_audit import audit
from app.workflow.experiment_tables import experiments
from app.workflow.paper_extract import extract


FINGERPRINT = "0146358c9add563b06eb410ae2ed6f5ee9a8b8877c4edbf3409ef7f4a51b47a6"


def _paper(number, source):
    if isinstance(source, list):
        # Every table has a method and a limitation in the synthetic abstract.
        abstract = "We propose an encoder. The method is limited to short queries."
        rows = []
        for i, cells in enumerate(source):
            tag = "td" if i else "th"
            row = "".join(f"<{tag}>{escape(c)}</{tag}>" for c in cells)
            rows.append(f"<tr>{row}</tr>")
        body = "<table>" + "".join(rows) + "</table>"
    else:
        abstract = source.get("abstract", "")
        body = f"<p>{escape(source['body'])}</p>" if source.get("body") else ""

    parts = _parse("html", f"<article>{body}</article>".encode()) if body else []
    passages = [dict(article_id=str(number), ordinal=i, section=section, locator=locator,
                     text=text, url=f"https://example.invalid/{number}#{anchor}")
                for i, (section, locator, text, anchor) in enumerate(parts, 1)]
    return dict(number=number, has_fulltext=bool(parts), experiments=experiments(passages),
                **extract(abstract, passages))


def _group(group):
    # A correct alert with a wrong source, row, decimal string or condition still fails.
    values = [(v["number"], v["value"], v["ordinal"]) if isinstance(v, dict) else tuple(v)
              for v in group["values"]]
    return (group["model"], group["dataset"], group["metric"], group["unit"],
            tuple(sorted(group["conditions"])), tuple(sorted(values)))


def evaluate():
    text = (DATASETS / "deep_v1.json").read_text(encoding="utf-8")
    if sha256(text.encode()).hexdigest() != FINGERPRINT:
        raise ValueError("Unexpected synthetic audit fixture fingerprint")
    data = json.loads(text)
    hits, totals, misses = Counter(), Counter(), {}

    def check(key, metric, ok):
        totals[metric] += 1
        hits[metric] += int(ok)
        if not ok:
            misses.setdefault(key, []).append(metric)

    for case in data["tables"] + data["coverage"]:
        key = case["id"]
        papers = [_paper(n, p) for n, p in enumerate(case["papers"], 1)]
        expected = Counter(map(_group, case.get("conflicts", [])))
        if "conflicts" in case:
            # Negative cases must actually contain the measurements that might be confused.
            check(key, "parsed_tables", all(len(p["experiments"]) == len(raw) - 1
                                           for p, raw in zip(papers, case["papers"], strict=True)))
            counts = dict.fromkeys(("papers", "fulltext", "method", "result", "limitation"), len(papers))
            gaps, level = (["数值分歧"], "partial") if expected else ([], "strong")
        else:
            counts, gaps, level = case["counts"], case["gaps"], case["level"]

        output = audit({"papers": papers})
        actual = Counter(map(_group, output["conflicts"]))
        check(key, "positive_tables" if expected else "no_false_alert", actual == expected)
        check(key, "counts", output["counts"] == counts)
        check(key, "gaps", sorted(output["gaps"]) == sorted(gaps))
        check(key, "level", output["level"] == level)

    scores = {k: {"hits": hits[k], "total": totals[k]} for k in sorted(totals)}
    return {"dataset_sha256": FINGERPRINT, "scope": "synthetic evidence audit",
            "cases": len(data["tables"]) + len(data["coverage"]), "scores": scores,
            "misses": misses, "passed": not misses}


if __name__ == "__main__":
    report = evaluate()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["passed"]:
        raise SystemExit(1)
