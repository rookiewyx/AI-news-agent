"""Offline labelled comparisons. Run on isolated, synthetic papers only."""
from __future__ import annotations

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from app.ingestion import paper_text
from app.ingestion.catalog import ARXIV_SOURCE, make_article
from app.paths import DATASETS
from app.storage.store import Store
from app.workflow.paper_comparison import analyze


FINGERPRINT = "74b4ae5bf8f9fcaa4bbb8ab1c52ad57178bb7b85a374c2454e979d223c9c25b0"


def _article(paper):
    revision = 2 if paper.get("updated") else 1
    url = f"https://arxiv.org/abs/2401.{paper['wid'][1:]}v{revision}"
    article = make_article(ARXIV_SOURCE, paper["title"], paper["summary"], url, paper["published"],
                           updated=paper.get("updated", ""), plain_text=True)
    article["paper"] = {"openalex_id": paper["wid"], "referenced_works": paper.get("references", [])}
    return article


def _seed(store, cases):
    # Several unrelated works precede a selected work in the five-item library preview.
    # The comparison must resolve the full set of selected references independently.
    papers = [p for case in cases for p in case["papers"]]
    articles = {p["wid"]: _article(p) for p in papers}
    for wid in {w for p in papers for w in p.get("references", [])} - articles.keys():
        articles[wid] = _article(dict(wid=wid, title=f"Outside selection {wid}", published="", summary=""))
    with store.connection() as db:
        store._save_articles(db, list(articles.values())[::-1])

    # Keep the source map independent of the comparison's own evidence objects.
    sources = {}
    for p in papers:
        wid = p["wid"]
        row = articles[wid]
        sources[wid] = {0: {"text": p["summary"], "url": row["url"]}}
        if not p.get("body"):
            continue
        fmt = p.get("format", "html")
        url = row["url"].replace("/abs/", f"/{fmt}/") + f"v{row['revision']}"
        parts = []
        for i, (section, text) in enumerate(p["body"], 1):
            locator = f"第 {i} 页" if fmt == "pdf" else f"第 {i} 段"
            fragment = f"page={i}" if fmt == "pdf" else f"p{i}"
            parts.append((section, locator, text, fragment))
            sources[wid][i] = dict(text=text, section=section, locator=locator, url=f"{url}#{fragment}")
        with store.connection() as db:
            original, _ = paper_text._source(db, row["id"])
        paper_text._save(store, row["id"], original, fmt, url, json.dumps(parts).encode(), parts)
    return articles, sources


def _anchored(fact, excerpts, revision):
    ordinal, quote = fact["ordinal"], fact["quote"]
    src = excerpts.get(ordinal)
    if not src or not quote.strip() or len(quote) > 420 or quote not in src["text"]:
        return False
    if ordinal == 0:
        return fact["url"] in {src["url"], src["url"] + f"v{revision}"}
    return all(fact[k] == src[k] for k in ("url", "section", "locator"))


def _metric(item):
    return tuple(item[k].casefold() for k in ("dataset", "metric", "unit"))


def _score_paper(gold, paper, row, excerpts, label, totals, hits, errors):
    facts = paper["results"] + [paper[k] for k in ("method", "limitation") if paper[k]]
    if bool(gold.get("body")) != paper["has_fulltext"]:
        errors.append(label + "/source")
    if gold.get("empty") and facts:
        errors.append(label + "/unsupported")
    for fact in facts:
        totals["quotes"] += 1
        if _anchored(fact, excerpts, row["revision"]):
            hits["quotes"] += 1
        else:
            errors.append(label + "/anchor")

    for kind in ("method", "limitation"):
        if kind in gold:
            ordinal, phrase = gold[kind]
            totals[kind] += 1
            if paper[kind] and paper[kind]["ordinal"] == ordinal and phrase in paper[kind]["quote"]:
                hits[kind] += 1

    labels = gold.get("results", [])
    for ordinal, dataset, metric, value, unit in labels:
        candidates = [r for r in paper["results"] if r["ordinal"] == ordinal and value in r["quote"]]
        totals["result_quotes"] += 1
        hits["result_quotes"] += bool(candidates)
        totals["measurements"] += 1
        key = (dataset.casefold(), metric.casefold(), unit.casefold())
        hits["measurements"] += any(_metric(r) == key and r["value"] == value for r in candidates)

    # A conservative omission is a recall miss. Wrong numbers, wrong units or
    # inventing a dataset for an unspecified benchmark are unsafe assertions.
    for r in paper["results"]:
        if r["value"] and not any(
            r["ordinal"] == ordinal and r["value"] == value and value in r["quote"]
            and (not r["dataset"] or r["dataset"].casefold() == dataset.casefold())
            and r["metric"].casefold() == metric.casefold() and r["unit"] == unit
            for ordinal, dataset, metric, value, unit in labels
        ):
            errors.append(label + "/measurement")


def _score_case(case, comparison, rows, sources, totals, hits, errors):
    name, papers = case["id"], case["papers"]
    numbers = {p["wid"]: n for n, p in enumerate(papers, 1)}
    if [p["number"] for p in comparison["papers"]] != list(numbers.values()):
        errors.append(name + "/order")
        return
    if any(word in json.dumps(comparison, ensure_ascii=False) for word in case.get("forbidden", [])):
        errors.append(name + "/quarantine")
    for n, (gold, paper, row) in enumerate(zip(papers, comparison["papers"], rows), 1):
        _score_paper(gold, paper, row, sources[gold["wid"]], f"{name}/{n}", totals, hits, errors)

    dates = sorted(enumerate((r["published_at"] for r in rows), 1), key=lambda p: p[1] or "z")
    timeline = [(entry["number"], entry["published_at"]) for entry in comparison["timeline"]]
    totals["timelines"] += 1
    hits["timelines"] += dates == timeline
    if dates != timeline:
        errors.append(name + "/publication_dates")
    expected = {(n, numbers[ref]) for n, p in enumerate(papers, 1)
                for ref in p.get("references", []) if ref in numbers}
    refs = [(edge["from_number"], edge["to_number"]) for edge in comparison["references"]]
    if set(refs) - expected or len(set(refs)) != len(refs):
        errors.append(name + "/references")
    totals["references"] += len(expected)
    hits["references"] += len(set(refs) & expected)

    # Each positive pair is independently labelled against its first result.
    pairs = {tuple(pair) for pair in case["shared"]}
    totals["shared_metrics"] += len(pairs)
    matched = set()
    for group in comparison["shared_metrics"]:
        values = {item["number"]: item["value"] for item in group["values"]}
        pair = tuple(sorted(values))
        if pair not in pairs or pair in matched or len(values) != len(group["values"]):
            errors.append(name + "/false_comparison")
            continue
        for n in pair:
            _, dataset, metric, value, unit = papers[n - 1]["results"][0]
            if (_metric(group) != (dataset.casefold(), metric.casefold(), unit.casefold())
                    or values[n] != value or not any(
                        _metric(r) == _metric(group) and r["value"] == value
                        for r in comparison["papers"][n - 1]["results"])):
                errors.append(name + "/comparison_values")
                break
        else:
            matched.add(pair)
    hits["shared_metrics"] += len(matched)


def evaluate():
    text = (DATASETS / "comparison_v1.json").read_text(encoding="utf-8")
    if sha256(text.encode()).hexdigest() != FINGERPRINT:
        raise ValueError("Unexpected comparison fixture fingerprint")
    cases = json.loads(text)["cases"]
    totals, hits, errors, misses = Counter(), Counter(), [], {}
    with TemporaryDirectory() as folder:
        store = Store(Path(folder) / "comparison.sqlite3")
        articles, sources = _seed(store, cases)
        for case in cases:
            rows = [articles[p["wid"]] for p in case["papers"]]
            selected = [r["id"] for r in rows]
            snapshot, comparison = analyze(store, selected)
            if [r["id"] for r in snapshot] != selected:
                errors.append(case["id"] + "/scope")
            before = totals - hits
            _score_case(case, comparison, rows, sources, totals, hits, errors)
            missed = (totals - hits) - before
            if missed:
                misses[case["id"]] = dict(missed)

    # A single hit cannot conceal a large regression in a category.
    scores = {key: {"hits": hits[key], "total": totals[key]} for key in sorted(totals)}
    return {"dataset_sha256": FINGERPRINT, "cases": len(cases), "papers": sum(len(c["papers"]) for c in cases),
            "scores": scores, "misses": misses, "errors": errors,
            "passed": not errors and bool(totals) and all(hits[k] * 10 >= total * 9 for k, total in totals.items())}


if __name__ == "__main__":
    report = evaluate()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["passed"]:
        raise SystemExit(1)
