"""Run the real batch parser against three fixed publications in a disposable database."""
import argparse
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from app.ingestion.catalog import ARXIV_SOURCE, make_article
from app.ingestion.paper_text import MAX_CHUNKS, read_passages, table_rows
from app.paper_api import ArxivGate
from app.security.content import risky_evidence
from app.storage.store import Store
from app.workflow.fulltext_batches import FulltextBatches
from app.workflow.paper_comparison import analyze


STUDIES = {
    "2303.11366v4": "Reflexion",
    "2305.10601v2": "Tree of Thoughts",
    "2602.02842v1": "Chain of Simulation",
}


async def evaluate():
    with TemporaryDirectory() as folder:
        store = Store(Path(folder) / "fulltext.sqlite3")
        papers = [make_article(ARXIV_SOURCE, title, "", "https://arxiv.org/abs/" + key, "")
                  for key, title in STUDIES.items()]
        ids = [p["id"] for p in papers]
        with store.connection() as db:
            store._save_articles(db, papers)
        async with httpx.AsyncClient(headers={"User-Agent": "FrontierRadar/1.0 (fulltext sample)"}) as client:
            batches = FulltextBatches(store, client, asyncio.Lock(), ArxivGate())
            batches.initialize()
            try:
                await batches.submit(ids, "sample")
                await batches.task
                job, = batches.list()
            finally:
                await batches.close()
        _, report = analyze(store, ids)
        results = []
        with store.connection() as db:
            for key, item, paper in zip(STUDIES, job["items"], report["papers"], strict=True):
                passages = read_passages(db, item["id"], limit=MAX_CHUNKS, layout=True)
                usable = [p for p in passages if not risky_evidence({"passage": p})]
                rows = paper["experiments"]
                results.append(dict(publication=key, status=item["status"], reason=item["reason"],
                                    format=item["format"], passages=len(passages),
                                    candidate_rows=len(table_rows(usable)), displayed_rows=len(rows),
                                    metrics=sorted({m["metric"] for row in rows for m in row["metrics"]})))
        return {"live": True, "results": results,
                "passed": all(r["status"] == "done" and r["displayed_rows"] > 0 for r in results)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Download three public arXiv documents. No model calls.")
    if parser.parse_args().live:
        result = asyncio.run(evaluate())
    else:
        result = {"live": False, "publications": list(STUDIES)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("passed") is False:
        raise SystemExit(1)
